from deskdora.planners import BuiltinPlanner, FastPlanner, PlanError
import pytest

class Counting:
    name="counting"; model="m"
    def __init__(self): self.calls=0
    def plan(self, goal, observation, history=None):
        self.calls+=1
        return {"steps":[{"action":"open_app","app":"files"}]}

def test_direct_goal_skips_model():
    c=Counting(); f=FastPlanner(c)
    plan=f.plan("Open files", None)
    assert c.calls==0 and f.used_direct and plan

def test_complex_goal_one_model_call():
    c=Counting(); f=FastPlanner(c)
    f.plan("Write a poem about the moon and save it somewhere nice", None)
    assert c.calls==1 and not f.used_direct

def test_builtin_only_still_refuses_unknown():
    f=FastPlanner(BuiltinPlanner())
    with pytest.raises(PlanError):
        f.plan("Write a poem about the moon", None)
