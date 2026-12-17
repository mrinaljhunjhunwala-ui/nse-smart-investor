"""dashboard/shared/fresh_code: a new deploy drops the repo's modules so the next import is fresh."""
import importlib
import sys

from dashboard.shared import fresh_code as fc


def test_new_deploy_reimports_project_module(tmp_path, monkeypatch):
    pkg = tmp_path / "fcdemo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "books.py").write_text("BOOKS = ['old']\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(fc, "ROOT", str(tmp_path))
    monkeypatch.setattr(fc, "PACKAGES", ("fcdemo",))
    monkeypatch.setattr(fc, "_seen", None)
    stamp = {"v": "commit-a"}
    monkeypatch.setattr(fc, "_stamp", lambda: stamp["v"])
    try:
        assert importlib.import_module("fcdemo.books").BOOKS == ["old"]
        assert fc.refresh_if_deployed() is False          # first sight: only records the version
        assert fc.refresh_if_deployed() is False          # same version: nothing to do

        (pkg / "books.py").write_text("BOOKS = ['old', 'blend']\n")
        stamp["v"] = "commit-b"                           # a merge landed
        assert fc.refresh_if_deployed() is True
        assert "fcdemo.books" not in sys.modules
        assert "json" in sys.modules                      # third-party / stdlib untouched
        assert importlib.import_module("fcdemo.books").BOOKS == ["old", "blend"]
        assert fc.refresh_if_deployed() is False
    finally:
        for n in [n for n in sys.modules if n.split(".")[0] == "fcdemo"]:
            sys.modules.pop(n)


def test_never_raises(monkeypatch):
    def boom():
        raise OSError("no .git")
    monkeypatch.setattr(fc, "_stamp", boom)
    assert fc.refresh_if_deployed() is False


def test_stamp_reads_packed_ref(tmp_path, monkeypatch):
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "packed-refs").write_text("# pack-refs\nabc123 refs/heads/main\n")
    monkeypatch.setattr(fc, "ROOT", str(tmp_path))
    assert fc._stamp() == "abc123"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "refs" / "heads" / "main").write_text("def456\n")   # loose ref wins
    assert fc._stamp() == "def456"
