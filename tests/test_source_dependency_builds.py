import hashlib
import io
import json
from pathlib import Path
import tarfile
import zipfile

import pytest

from harness.project_build import BuildBlocker, _materialize_pylock
from harness.project_dependency_build import validate_source_builds, build_source_dependencies


@pytest.mark.parametrize('pin', [
    {'name':'../bad','version':'1.0','sha256':'0'*64},
    {'name':'demo','version':'>=1','sha256':'0'*64},
    {'name':'demo','version':'1.0','sha256':'bad'},
    {'name':'demo','version':'1.0','sha256':'0'*64,'url':'https://example.com'},
])
def test_source_recipes_reject_unpinned_or_executable_inputs(pin):
    with pytest.raises(ValueError):
        validate_source_builds([pin])


def test_source_hash_is_checked_before_any_backend_runs(tmp_path, monkeypatch):
    from harness import projects
    monkeypatch.setattr(projects, '_pypi_source', lambda *a: ('demo','1.0',b'source','1'*64,'https://example.com/source'))
    with pytest.raises(BuildBlocker, match='dependency-source-hash-mismatch'):
        build_source_dependencies(tmp_path, [{'name':'demo','version':'1.0','sha256':'0'*64}], tmp_path/'build')


def test_source_recipe_rejects_in_tree_backend_before_execution(tmp_path, monkeypatch):
    from harness import projects
    out=io.BytesIO()
    with tarfile.open(fileobj=out,mode='w:gz') as bundle:
        content=b'[build-system]\nrequires=[]\nbuild-backend="evil"\nbackend-path=["."]\n'
        info=tarfile.TarInfo('demo/pyproject.toml');info.size=len(content);bundle.addfile(info,io.BytesIO(content))
    blob=out.getvalue();digest=hashlib.sha256(blob).hexdigest()
    monkeypatch.setattr(projects,'_pypi_source',lambda *a:('demo','1.0',blob,digest,'https://example.com/source'))
    with pytest.raises(BuildBlocker,match='unsupported-dependency-backend'):
        build_source_dependencies(tmp_path,[{'name':'demo','version':'1.0','sha256':digest}],tmp_path/'build')


@pytest.mark.parametrize('allowed,wrong_hash', [(True,False),(False,False),(True,True)])
def test_local_wheel_hashes_only_come_from_approved_builds(tmp_path,allowed,wrong_hash):
    wheel=tmp_path/'source_only-1.0-py3-none-any.whl'
    with zipfile.ZipFile(wheel,'w') as bundle:
        bundle.writestr('source_only-1.0.dist-info/METADATA','Metadata-Version: 2.1\nName: source-only\nVersion: 1.0\n')
    lock=tmp_path/'pylock.toml'
    lock.write_text('[[packages]]\nname="source-only"\nversion="1.0"\n[[packages.wheels]]\npath='+json.dumps(wheel.name)+'\n'+('hashes={sha256="'+'0'*64+'"}\n' if wrong_hash else ''))
    if allowed and not wrong_hash:
        rows=_materialize_pylock(lock,tmp_path/'output',local_wheels=[wheel])
        assert rows[0]['sha256']==hashlib.sha256(wheel.read_bytes()).hexdigest()
    else:
        with pytest.raises(BuildBlocker):
            _materialize_pylock(lock,tmp_path/'output',local_wheels=[wheel] if allowed else [])


@pytest.mark.parametrize('owned', [True,False])
def test_stdlib_namespace_overlay_requires_library_owned_definition(tmp_path,monkeypatch,owned):
    import sys
    import types
    import json
    from harness.project_test_runner import provenance
    parent=types.ModuleType('overlay_fixture')
    parent.__file__=str(tmp_path/('site/overlay.py' if owned else 'outside.py'))
    namespace_type=type('Overlay',(types.SimpleNamespace,),{'__module__':parent.__name__})
    parent.json=namespace_type(**vars(json))
    monkeypatch.setitem(sys.modules,parent.__name__,parent)
    monkeypatch.setitem(sys.modules,parent.__name__+'.json',parent.json)
    if owned:
        assert provenance([parent.__name__],tmp_path/'site')[parent.__name__+'.json']==[parent.__file__]
    else:
        with pytest.raises(RuntimeError,match='provenance failed'):
            provenance([parent.__name__],tmp_path/'site')


def test_bounded_zip_fixture_stays_in_memory_and_has_observable_contents():
    from harness.workload_operations import _zip_fixture
    archive=_zip_fixture(json.dumps({'folder/a.txt':'hello','../virtual.txt':'still in memory'}))
    try:
        assert archive.filename is None
        assert archive.read('folder/a.txt')==b'hello'
        assert archive.read('../virtual.txt')==b'still in memory'
    finally:
        archive.close()
    for value in [[], {'a':42}, {str(n):'x' for n in range(129)}]:
        with pytest.raises(ValueError):
            _zip_fixture(json.dumps(value))
