import numpy as np
import pytest
import torch
import yaml
from pymss_core import get_model_from_config

from pymss import ModelTypeDetectionError, load_audio
from pymss.graph import run_dag
from pymss.graph.yaml_compiler import compile_workflow_to_dag
from pymss.workflow import load_workflow_data
from test.test_audio_downmix import write_layout_wav


@pytest.fixture(scope="module", autouse=True)
def load_builtin_nodes():
    from pymss.graph.core import _load_builtin_nodes

    _load_builtin_nodes()


@pytest.fixture
def custom_model(tmp_path):
    config = {
        "audio": {"chunk_size": 128, "sample_rate": 44100, "num_channels": 2},
        "model": {
            "dim": 8, "depth": 1, "heads": 2, "dim_head": 4,
            "stereo": True, "num_stems": 1,
            "time_transformer_depth": 1, "freq_transformer_depth": 1,
            "freqs_per_bands": [4, 5], "stft_n_fft": 16,
            "stft_hop_length": 4, "stft_win_length": 16, "mask_estimator_depth": 1,
        },
        "training": {"instruments": ["vocals", "other"], "target_instrument": "vocals", "use_amp": False},
        "inference": {"batch_size": 1, "overlap_size": 16},
    }
    config_path = tmp_path / "model.yaml"
    model_path = tmp_path / "model.ckpt"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    model, _ = get_model_from_config("bs_roformer", config_path)
    torch.save(model.state_dict(), model_path)
    audio = np.sin(np.arange(256, dtype=np.float32) * 0.1)[None, :] * 0.1
    input_path = tmp_path / "input.wav"
    write_layout_wav(input_path, audio, "mono", sample_rate=44100)
    return model_path, config_path, config, input_path, audio


def custom_dag(model_path, config_path, model_type):
    workflow = load_workflow_data({"version": 1, "steps": [{
        "id": "split", "model_path": str(model_path), "config_path": str(config_path),
        "model_type": model_type, "device": "cpu", "stems": ["vocals", "other"],
        "save": {"vocals": "vocals", "other": "other"},
    }]})
    return compile_workflow_to_dag(workflow)


def assert_saved_stems(paths, expected):
    assert len(paths) == 2
    stems = []
    for path in paths:
        audio, rate = load_audio(path)
        assert rate == 44100
        assert audio.shape == expected.shape
        assert np.isfinite(audio).all()
        stems.append(audio)
    np.testing.assert_allclose(sum(stems), expected, atol=1e-6)


@pytest.mark.parametrize("model_type", ["auto", "bs_roformer"])
def test_compiled_workflow_loads_explicit_paths_without_registration(tmp_path, monkeypatch, custom_model, model_type):
    from pymss.graph import nodes

    model_path, config_path, config, input_path, audio = custom_model
    if model_type != "auto":
        config["model_type"] = "unknown"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    def reject_registry_lookup(name):
        pytest.fail(f"An explicit model path must not require registry lookup: {name}")

    monkeypatch.setattr(nodes, "_resolve_user_model", reject_registry_lookup)
    dag = custom_dag(model_path, config_path, model_type)
    paths = run_dag(dag, input_path=str(input_path), output_dir=tmp_path / "out", device="cpu")
    assert_saved_stems(paths, audio[0])


def test_compiled_auto_keeps_detection_error(tmp_path, custom_model):
    model_path, config_path, config, input_path, _ = custom_model
    config["model_type"] = "unknown"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    dag = custom_dag(model_path, config_path, "auto")
    with pytest.raises(ModelTypeDetectionError, match="Set model_type explicitly"):
        run_dag(dag, input_path=str(input_path), output_dir=tmp_path / "out", device="cpu")
    assert not list((tmp_path / "out").rglob("*.wav"))


def test_negative_yaml_batch_does_not_create_silent_outputs(tmp_path, custom_model):
    model_path, config_path, config, input_path, _ = custom_model
    config["inference"]["batch_size"] = -1
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    dag = custom_dag(model_path, config_path, "bs_roformer")
    with pytest.raises(ValueError, match="batch_size"):
        run_dag(dag, input_path=str(input_path), output_dir=tmp_path / "out", device="cpu")
    assert not list((tmp_path / "out").rglob("*.wav"))


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name, aliases, dotted, query", [
    ("Voice", [], "voice.v2", "VOICE"),
    ("Backing", ["Choir"], "choir.ckpt", "CHOIR"),
])
def test_explicit_names_take_priority_over_stems(tmp_path, reverse, name, aliases, dotted, query):
    from pymss import user_models

    registry = tmp_path / "registry.json"
    entries = [(name, aliases), (dotted, [])]
    if reverse:
        entries.reverse()
    for key, alternate in entries:
        user_models.register_user_model(
            key, "bs_roformer", tmp_path / f"{key}.ckpt", tmp_path / "model.yaml",
            aliases=alternate, require_exists=False, path=registry,
        )

    assert user_models.get_user_model_entry(dotted.upper(), path=registry).name == dotted
    assert user_models.get_user_model_entry(query, path=registry).name == name
    assert user_models.unregister_user_model(query, path=registry).name == name
    assert [entry.name for entry in user_models.list_user_models(path=registry)] == [dotted]
    assert user_models.get_user_model_entry(query, path=registry).name == dotted


@pytest.mark.parametrize("widget, expected", [("Default", 1), ("", 1), (3, 3)])
def test_named_custom_graph_inherits_registered_batch(tmp_path, monkeypatch, custom_model, widget, expected):
    from pymss import user_models
    from pymss.separator import MSSeparator

    model_path, config_path, config, input_path, audio = custom_model
    config["inference"]["batch_size"] = 8
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(user_models, "DEFAULT_USER_MODELS_PATH", tmp_path / "registry.json")
    user_models.register_user_model("registered", "bs_roformer", model_path, config_path,
                                    aliases=["alias"], inference_params={"batch_size": 1})
    other_path = tmp_path / "alias.ckpt"
    other_model, _ = get_model_from_config("bs_roformer", config_path)
    torch.save(other_model.state_dict(), other_path)
    user_models.register_user_model("Alias.ckpt", "bs_roformer", other_path, config_path,
                                    inference_params={"batch_size": 4})
    try:
        dag = custom_dag(model_path, config_path, "bs_roformer")
        split = next(node for node in dag.nodes if node.id == "step:split")
        split.data.pop("model_path")
        split.data.pop("config_path")
        split.data["widgets_values"][0] = "alias"
        params = next(node for node in dag.nodes if node.id == "params:split")
        params.data["widgets_values"][0] = widget
        loaded = []
        load = MSSeparator.load_model

        def capture(separator):
            model, cfg = load(separator)
            loaded.append((str(separator.model_path), cfg.inference.batch_size))
            return model, cfg

        monkeypatch.setattr(MSSeparator, "load_model", capture)
        paths = run_dag(dag, input_path=str(input_path), output_dir=tmp_path / "out", device="cpu")
        assert loaded == [(str(model_path), expected)]
        assert_saved_stems(paths, audio[0])
    finally:
        user_models.clear_user_model_caches()


def test_registered_custom_graph_still_resolves_model_name(tmp_path, monkeypatch, custom_model):
    from pymss.graph import nodes

    model_path, config_path, _, input_path, audio = custom_model
    dag = custom_dag(model_path, config_path, "auto")
    node = next(node for node in dag.nodes if node.id == "step:split")
    data = nodes.node_data(node)
    data.pop("model_path", None)
    data.pop("config_path", None)
    data["widgets_values"][0] = "registered-model"
    names = []

    def resolve(name):
        names.append(name)
        return {"model_path": str(model_path), "config_path": str(config_path)}

    monkeypatch.setattr(nodes, "_resolve_user_model", resolve)
    paths = run_dag(dag, input_path=str(input_path), output_dir=tmp_path / "out", device="cpu")
    assert names == ["registered-model"]
    assert_saved_stems(paths, audio[0])
