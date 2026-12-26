"""Dedicated SQLite journal. Existing arbitrary SQLite databases are refused."""
import json
from pathlib import Path
import sqlite3
from datetime import datetime, timedelta, timezone

SQL = Path(__file__).with_name("migrations") / "rz_audit_v1.sql"
TABLES = {"rz_events", "rz_decisions", "rz_plans", "rz_outcomes", "rz_watermarks", "rz_legs"}


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def utc(t):
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    if t.tzinfo is None or t.utcoffset() != timedelta(0):
        raise ValueError("RZ_UTC")
    return t.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class AuditStore:
    def __init__(self, directory):
        root = Path(directory).resolve(strict=True)
        path = root / "rz_shadow_v1.sqlite3"
        if path.is_symlink() or path.resolve().parent != root:
            raise ValueError("RZ_UNSAFE_DB")
        self.db = sqlite3.connect(path, timeout=1)
        try:
            tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables - TABLES or self.db.execute("PRAGMA user_version").fetchone()[0] not in (0,1):
                raise ValueError("RZ_FOREIGN_DB")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript(SQL.read_text(encoding="utf-8"))
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def _put(self, table, values, nkeys):
        if table not in TABLES:
            raise ValueError("RZ_TABLE")
        names = [r[1] for r in self.db.execute("PRAGMA table_info("+table+")")]
        where = " AND ".join(k+"=?" for k in names[:nkeys])
        prior = self.db.execute("SELECT * FROM "+table+" WHERE "+where,values[:nkeys]).fetchone()
        if prior is None:
            self.db.execute("INSERT INTO "+table+" VALUES("+",".join("?"*len(values))+")",values)
        elif tuple(values) != prior:
            raise ValueError("RZ_KEY_CONFLICT")

    def _put_plan(self, values):
        """A2 (R2): запись плана с совместимостью старого формата v0.5.

        Повторно доставленное неизменённое событие пишет payload с
        scenario/branch, а запись v0.5 их не содержала. Старая запись
        совместима с новым представлением, только если совпадают все
        остальные поля строки и исходные факты payload (payload без
        scenario/branch равен сохранённому). Общий `_put` не ослабляется:
        любое иное расхождение (включая действительное изменение плана) —
        RZ_KEY_CONFLICT. Прежняя запись, исход и ноги сделки не меняются."""
        names = [r[1] for r in self.db.execute("PRAGMA table_info(rz_plans)")]
        prior = self.db.execute(
            "SELECT * FROM rz_plans WHERE " + names[0] + "=?",
            (values[0],)).fetchone()
        if prior is None:
            self.db.execute("INSERT INTO rz_plans VALUES("
                            + ",".join("?" * len(values)) + ")", values)
            return
        if tuple(values) == prior:
            return
        if tuple(values[:-1]) != tuple(prior[:-1]):
            raise ValueError("RZ_KEY_CONFLICT")
        try:
            old = json.loads(prior[-1])
            new = json.loads(values[-1])
        except (TypeError, ValueError):
            raise ValueError("RZ_KEY_CONFLICT")
        if (isinstance(old, dict) and isinstance(new, dict)
                and old == {k: v for k, v in new.items()
                            if k not in ("scenario", "branch")}):
            return
        raise ValueError("RZ_KEY_CONFLICT")

    def append(self, event, profile):
        key, eid = event["config_hash"], event["event_id"]
        t = utc(event["as_of_utc"])
        if not profile.enabled or key != profile.config_hash or not eid:
            raise ValueError("RZ_PROFILE")
        if utc(event["observed_at_utc"]) > t:
            raise ValueError("RZ_LOOKAHEAD")
        d = event["decision"]
        cid, plan = event.get("candidate_id"), d.get("plan")
        with self.db:
            self._put("rz_events", (key,eid,t,dump(event)), 2)
            if cid and event.get("kind") in ("candidate","rejected"):
                ref = cid + ":" + profile.model_version if plan else None
                for row in d.get("filters", ()):
                    self._put("rz_decisions", (cid,row["stage"],row["filter_id"],profile.version,
                        dump(dict(row, plan_ref=ref, synthetic_plan=bool(plan),
                                  base_eligible=event.get("base_eligible"),as_of_utc=t))),4)
                if plan:
                    if utc(plan["earliest_open_utc"]) < t:
                        raise ValueError("RZ_BACKDATE")
                    # A2: scenario/branch из решения — чтобы восстановление
                    # (resolve_pending) применяло те же правила, что и первый
                    # запуск, а не строжайшую комбинацию для «неизвестного».
                    payload = dump(dict(plan=plan,side=event["side"],symbol=event["symbol"],
                                        tick=event["tick"],quality=d.get("quality"),signal_close=event.get("signal_close"),
                                        midpoint=event.get("dr",{}).get("eq") if d.get("branch","").startswith("trend/") else None,
                                        scenario=d.get("scenario"),branch=d.get("branch")))
                    self._put_plan((ref,cid,key,1,t,payload))
                    self.db.execute("INSERT OR IGNORE INTO rz_outcomes VALUES(?,?,?,?,?)",
                                    (ref,profile.model_version,"PENDING",t,"{}"))
            self.db.execute("""INSERT INTO rz_watermarks VALUES(?,?,?,?,?,?)
                ON CONFLICT(stream_id,symbol,tf,config_hash) DO UPDATE SET
                segment_id=excluded.segment_id,as_of_utc=excluded.as_of_utc
                WHERE excluded.as_of_utc > rz_watermarks.as_of_utc""",
                ("flow",event["symbol"],event["tf"],key,event["segment_id"],t))

    def pending(self):
        return list(self.db.execute("""SELECT p.plan_ref,p.payload,o.model_version FROM rz_plans p
            JOIN rz_outcomes o USING(plan_ref) WHERE o.status IN ('PENDING','CENSORED_END')
            ORDER BY p.decision_utc,p.plan_ref"""))

    def event_for(self, ref):
        """A2 (R1/R2): проверяемый источник события-кандидата для записи
        плана (plan_ref = candidate_id:model_version).

        Источник применим, только если совпадают: идентичность кандидата
        (candidate_id из plan_ref и события), профиль (config_hash строки
        плана и события), инструмент (symbol), сторона (side), версия
        модели (суффикс plan_ref против model_version исхода), версия
        формата решения (schema=1, algorithm RZ-v0.5) и замороженный план
        решения с планом записи. Иначе — None (источник не доказывает
        правила записи)."""
        if not isinstance(ref, str) or ":" not in ref:
            return None
        cid, model = ref.rsplit(":", 1)
        row = self.db.execute("""SELECT p.config_hash, p.payload, o.model_version
            FROM rz_plans p JOIN rz_outcomes o USING(plan_ref)
            WHERE p.plan_ref=?""", (ref,)).fetchone()
        if row is None:
            return None
        config_hash, payload, model_version = row[0], row[1], row[2]
        if model and model != model_version:
            return None
        try:
            record = json.loads(payload)
        except ValueError:
            return None
        rows = self.db.execute("""SELECT payload, config_hash FROM rz_events
            WHERE json_extract(payload,'$.candidate_id')=?
              AND json_extract(payload,'$.kind')='candidate'
            ORDER BY as_of_utc DESC""", (cid,)).fetchall()
        for body, key in rows:
            if key != config_hash:
                continue
            try:
                ev = json.loads(body)
            except ValueError:
                continue
            d = ev.get("decision") or {}
            if d.get("schema") != 1 or d.get("algorithm") != "RZ-v0.5":
                continue
            if (ev.get("candidate_id") != cid or d.get("candidate_id") != cid
                    or ev.get("config_hash") != config_hash
                    or d.get("config_hash") != config_hash
                    or ev.get("symbol") != record.get("symbol")
                    or d.get("symbol") != record.get("symbol")
                    or ev.get("side") != record.get("side")
                    or d.get("side") != record.get("side")
                    or not isinstance(ev.get("tf"), str)
                    or ev.get("tf") != d.get("tf")
                    or d.get("plan") != record.get("plan")):
                continue
            return ev
        return None

    def save_outcome(self, ref, model, row):
        t = utc(row["observed_at"])
        if (row["status"] == "RESOLVED") != (row["net_r"] is not None):
            raise ValueError("RZ_UNRESOLVED_R")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            last = self.db.execute("SELECT status,as_of_utc,payload FROM rz_outcomes WHERE plan_ref=? AND model_version=?",
                                   (ref,model)).fetchone()
            if not last or t < last[1]:
                raise ValueError("RZ_STALE")
            if last[0] not in ("PENDING","CENSORED_END") or (t == last[1] and last[0] != "PENDING"):
                if last[2] != dump(row):
                    raise ValueError("RZ_KEY_CONFLICT")
                return
            for i, leg in enumerate(row["legs"]):
                at = datetime.fromisoformat(leg["utc"])
                is_open = at == datetime.fromisoformat(row["filled_at"]) or (
                    i == len(row["legs"])-1 and "GAP_STOP" in row["flags"])
                opened = at if is_open else at-timedelta(minutes=15)
                self._put("rz_legs",(ref,utc(opened),i,dump(leg)),3)
            self.db.execute("""UPDATE rz_outcomes SET status=?,as_of_utc=?,payload=?
                           WHERE plan_ref=? AND model_version=?""", (row["status"],t,dump(row),ref,model))

    def cancelled_at(self, ref):
        cid = ref.rsplit(":",1)[0]
        item = self.db.execute("""SELECT MIN(as_of_utc) FROM rz_events
            WHERE json_extract(payload,'$.kind')='cancel' AND
                  json_extract(payload,'$.candidate_id')=?""", (cid,)).fetchone()[0]
        return None if not item else datetime.fromisoformat(item)

    def export_events(self, config_hash):
        return [dict(id=key,**json.loads(body)) for key,body in self.db.execute(
            "SELECT event_id,payload FROM rz_events WHERE config_hash=? ORDER BY as_of_utc,event_id",
            (config_hash,))]

    def rows(self):
        return [dict(id=ref,model=model,status=status,decision_utc=when,
                     config_hash=key,**json.loads(plan),outcome=json.loads(result))
                for ref,model,status,when,key,plan,result in self.db.execute("""
                    SELECT p.plan_ref,o.model_version,o.status,p.decision_utc,
                           p.config_hash,p.payload,o.payload FROM rz_plans p
                    JOIN rz_outcomes o USING(plan_ref) ORDER BY p.plan_ref""")]
