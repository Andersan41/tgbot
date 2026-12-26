from scripts.compare_rz_shadow import runtime
import pytest


@pytest.mark.parametrize("over",[
    {"mode":"veto"},{"mode":"live"},{"enabled":False},{"approved_hashes":()},
    {"t1_go":False},{"model_version":"old"},{"version":"unknown"},{"capacity":0}])
def test_no_escalation(over):
    args=dict(enabled=True,mode="shadow",config_hash="d"*64,approved_hashes=("d"*64,),t1_go=True)
    with pytest.raises(ValueError):
        runtime.ShadowProfile(**{**args,**over})
