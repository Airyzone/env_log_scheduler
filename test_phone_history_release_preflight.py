import pytest

import phone_history_release_preflight as p


def test_exact_release_manifest_and_scope_fail_closed(tmp_path):
    expected = {}
    for role, names in p.FILES.items():
        folder = tmp_path / role
        folder.mkdir()
        expected[role] = {}
        for name in names:
            path = folder / name
            path.write_text(name)
            expected[role][name] = p.file_hash(path)
        if role != "envsys":
            (folder / ".env").write_text(
                f"{p.RESERVED}={p.DAY}\n{p.SCOPE}={p.DAY}\n{p.READ_GUARD}=1\n{p.COMPACT}=1\n")
    assert p.verify_release_files(tmp_path, expected)["runtime_and_database"] == "not_verified"
    (tmp_path / "env_b" / ".env").write_text(f"{p.RESERVED}={p.DAY}\n")
    with pytest.raises(RuntimeError, match="reader scope mismatch"):
        p.verify_release_files(tmp_path, expected)
    (tmp_path / "env_b" / ".env").write_text(
        f"{p.RESERVED}={p.DAY}\n{p.SCOPE}={p.DAY}\n{p.READ_GUARD}=1\n{p.COMPACT}=1\n")
    (tmp_path / "env_log_scheduler" / ".env").write_text(f"{p.RESERVED}=2024-08-18\n")
    with pytest.raises(RuntimeError, match="reserved date mismatch"):
        p.verify_release_files(tmp_path, expected)
    (tmp_path / "env_log_scheduler" / ".env").write_text(f"{p.RESERVED}={p.DAY}\n")
    (tmp_path / "envsys" / "main.dart.js").write_text("changed")
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        p.verify_release_files(tmp_path, expected)
