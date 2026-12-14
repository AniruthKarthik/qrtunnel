from pathlib import Path


def test_requirements_txt_has_no_local_paths_or_editable_artifacts():
    """Ensure requirements.txt contains clean dependency specifications without local paths."""
    req_file = Path(__file__).resolve().parent.parent / "requirements.txt"
    lines = req_file.read_text(encoding="utf-8").splitlines()
    for line in lines:
        line = line.strip()
        assert not line.startswith("file://"), f"Found local file URL in requirements.txt: {line}"
        assert "@ file://" not in line, f"Found local file URL in requirements.txt: {line}"
        assert line != "e==1.4.5", (
            f"Found invalid editable artifact package in requirements.txt: {line}"
        )


def test_pyproject_toml_configures_pythonpath_src():
    """Ensure pyproject.toml defines pythonpath = ['src'] for clean out-of-tree test execution."""
    pyproject_file = Path(__file__).resolve().parent.parent / "pyproject.toml"
    content = pyproject_file.read_text(encoding="utf-8")
    assert 'pythonpath = ["src"]' in content


def test_version_matches_project_metadata():
    import re

    from qrtunnel.constants import __version__

    metadata = Path(__file__).resolve().parents[1] / "pyproject.toml"
    version = re.search(r'^version\s*=\s*"([^"]+)"', metadata.read_text(), re.MULTILINE)[1]
    assert __version__ == version
