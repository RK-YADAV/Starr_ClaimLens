from copilot.policy_paths import policy_data_dir


def test_policy_data_dir_uses_external_path(tmp_path, monkeypatch):
    external = tmp_path / "policy-data"
    monkeypatch.setenv("POLICIES_DIR", str(external))

    assert policy_data_dir() == external.resolve()


def test_policy_data_dir_defaults_to_repository_path(monkeypatch):
    monkeypatch.delenv("POLICIES_DIR", raising=False)

    assert policy_data_dir().name == "policies"
