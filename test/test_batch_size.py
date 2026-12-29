import logging
from types import SimpleNamespace

import pytest

from pymss.cli import _parse_key_value
from pymss.config import AttrDict
from pymss.graph.core import DAGError, get_node_type
from pymss.graph.yaml_compiler import _build_params_node
from pymss.modules.vocal_remover import VRSeparator
from pymss.separator import MSSeparator
from pymss.user_models import get_user_model_entry, register_user_model
from pymss.workflow import WorkflowError, WorkflowStep, _merged_inference_params


@pytest.mark.parametrize(
    "model_params, override, expected", [({}, None, 1), ({"batch_size": 4}, None, 4), ({"batch_size": 4}, 1, 1)]
)
def test_mss_batch_size(model_params, override, expected):
    config = AttrDict({"inference": model_params, "audio": {}})
    MSSeparator.update_inference_params(SimpleNamespace(logger=None), config, {"batch_size": override})
    assert config.inference.batch_size == expected


@pytest.mark.parametrize("params, expected", [({}, 1), ({"batch_size": 3}, 3)])
def test_vr_batch_size(params, expected):
    common = {"logger": logging.getLogger(__name__), "torch_device": "cpu", "model_data": {"vr_model_param": "4band_44100"}}
    assert VRSeparator(common, params).batch_size == expected


def _execute_params(node):
    ctx = SimpleNamespace(current_node_id=node.id, nodes_by_id={node.id: node})
    return get_node_type(node.type).execute(ctx, {}).outputs[0].params


@pytest.mark.parametrize("kind", ["mss", "custom", "vr"])
@pytest.mark.parametrize(
    "value, expected",
    [(None, None), ("Default", None), ("  ", None), (1, 1), ("4", 4), (2.0, 2), (" 2.00 ", 2)],
)
def test_graph_batch_size(kind, value, expected):
    step = WorkflowStep(id="split", inference_params={} if value is None else {"batch_size": value})
    params = _execute_params(_build_params_node(step, kind))
    if expected is None:
        assert "batch_size" not in params
    else:
        assert type(params["batch_size"]) is int
        assert params["batch_size"] == expected


@pytest.mark.parametrize("value", [True, False, 0, -1, "0.0", 2.5, "2.5", "bad", float("inf"), float("nan")])
def test_invalid_batch_size(value):
    step = WorkflowStep(id="split", inference_params={"batch_size": value})
    with pytest.raises(DAGError, match="batch_size"):
        _execute_params(_build_params_node(step, "mss"))
    with pytest.raises(WorkflowError, match="batch_size"):
        _merged_inference_params(SimpleNamespace(defaults={}), step)


@pytest.mark.parametrize("key", ["chunk_size", "overlap_size"])
def test_other_size_widgets_still_require_integer_strings(key):
    step = WorkflowStep(id="split", inference_params={key: "2.0"})
    with pytest.raises(DAGError, match=key):
        _execute_params(_build_params_node(step, "mss"))


@pytest.mark.parametrize("params, expected", [({}, 6), ({"batch_size": 2}, 2), ({"batch_size": None}, 1)])
def test_workflow_batch_default_and_step_override(params, expected):
    node = _build_params_node(WorkflowStep(id="split", inference_params=params), "mss", 6)
    assert node.data["widgets_values"][0] == expected
    assert _execute_params(node)["batch_size"] == expected
    workflow = SimpleNamespace(defaults={"inference_params": {"batch_size": 6}})
    assert _merged_inference_params(workflow, WorkflowStep(id="split", inference_params=params))["batch_size"] == expected


@pytest.mark.parametrize("value", ["Default", " DEFAULT ", "", "  "])
def test_runner_default_masks_workflow_batch(value):
    workflow = SimpleNamespace(defaults={"inference_params": {"batch_size": 6}})
    step = WorkflowStep(id="split", inference_params={"batch_size": value})
    assert "batch_size" not in _execute_params(_build_params_node(step, "mss", 6))
    assert "batch_size" not in _merged_inference_params(workflow, step)


@pytest.mark.parametrize("value", [2.0, "2.0"])
def test_workflow_numeric_batch_default(value):
    workflow = SimpleNamespace(defaults={"inference_params": {"batch_size": value}})
    step = WorkflowStep(id="split")
    batch = _merged_inference_params(workflow, step)["batch_size"]
    assert type(batch) is int and batch == 2
    assert _execute_params(_build_params_node(step, "vr", value))["batch_size"] == 2


@pytest.mark.parametrize("explicit, expected", [(None, 4), (1, 1), (8, 8)])
def test_vr_yaml_batch_and_explicit_override(tmp_path, monkeypatch, explicit, expected):
    from pymss.modules.vocal_remover import vr_models

    path = tmp_path / "user.yaml"
    path.write_text("inference: {batch_size: 4, use_amp: false}", encoding="utf-8")
    monkeypatch.setattr(vr_models, "get_vr_model_metadata", lambda _: {
        "primary_stem": "Vocals", "secondary_stem": "Instrumental", "vr_model_param": "4band_44100",
    })
    monkeypatch.setattr(VRSeparator, "load_model", lambda self: None)
    sep = object.__new__(MSSeparator)
    sep.model_type, sep.model_path = "vr", "fixture.pth"
    sep.inference_params = {"batch_size": explicit}
    sep.config_path_given, sep.config_path = True, path
    sep.use_tta, sep.debug, sep.device = False, False, "cpu"
    sep.progress_callback = sep.target_instrument_override = None
    sep.logger = logging.getLogger(__name__)
    sep._log_model_config = lambda *args, **kwargs: None
    model, config = sep.load_model()
    assert model.batch_size == config.inference.batch_size == expected
    assert config.inference.use_amp is True


@pytest.mark.parametrize("raw", ["4", "4.0"])
def test_register_preserves_positive_integral_cli_batch(tmp_path, raw):
    path = tmp_path / "registry.json"
    register_user_model(
        "custom", "bs_roformer", tmp_path / "model.ckpt", tmp_path / "model.yaml",
        inference_params=_parse_key_value([f"batch_size={raw}"]), require_exists=False, path=path,
    )
    entry = get_user_model_entry("custom", path=path)
    assert type(entry.inference_params["batch_size"]) is int
    assert entry.inference_params["batch_size"] == 4


@pytest.mark.parametrize("raw", ["true", "-1", "0", "1.5"])
def test_register_rejects_invalid_cli_batch_before_writing(tmp_path, raw):
    path = tmp_path / "registry.json"
    with pytest.raises(ValueError, match="batch_size"):
        register_user_model(
            "custom", "bs_roformer", tmp_path / "model.ckpt", tmp_path / "model.yaml",
            inference_params=_parse_key_value([f"batch_size={raw}"]), require_exists=False, path=path,
        )
    assert not path.exists()
