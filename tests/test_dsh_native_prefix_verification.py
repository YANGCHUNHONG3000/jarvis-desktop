"""Real file metadata/bytes, transaction exit and no cross-operation cache."""
from pathlib import Path
import pytest
from agent_service import dsh_native_unified as u
from agent_service.dsh_native_verification import verification_transaction

def test_explicit_prefix_file_evidence_reused_only_within_same_read(tmp_path,monkeypatch):
    path=tmp_path/'evidence.json';path.write_bytes(b'original evidence')
    original=u._entry_uncached;reads=[]
    def counted(p):
        reads.append(p);return original(p)
    monkeypatch.setattr(u,'_entry_uncached',counted)
    prefix={'evidence.json':original(path)}
    with verification_transaction() as tx:
        for _ in range(4):u._check_prefix(tmp_path,prefix)
    assert reads==[path] and tx.stats['hits']==3
    with verification_transaction():u._check_prefix(tmp_path,prefix)
    assert reads==[path,path]

@pytest.mark.parametrize('change',['bytes','metadata','remove','replace'])
def test_prefix_hit_is_provisional_until_original_bytes_metadata_rechecked(tmp_path,change):
    path=tmp_path/'evidence';path.write_bytes(b'1234')
    prefix={'evidence':u._entry(path)}
    with pytest.raises(ValueError,match='verification_changed|verification_file_missing'):
        with verification_transaction():
            u._check_prefix(tmp_path,prefix);u._check_prefix(tmp_path,prefix)
            if change=='remove':path.unlink()
            elif change=='replace':
                replacement=tmp_path/'new';replacement.write_bytes(b'1234');replacement.replace(path)
            elif change=='metadata':
                import os
                s=path.stat();os.utime(path,ns=(s.st_atime_ns,s.st_mtime_ns+10_000_000))
            else:path.write_bytes(b'4321')

def test_directory_and_lease_never_memoized_and_outside_transaction_stays_fresh(tmp_path,monkeypatch):
    path=tmp_path/'lease';path.write_bytes(b'1')
    original=u._entry_uncached;reads=[]
    def counted(p):reads.append(p);return original(p)
    monkeypatch.setattr(u,'_entry_uncached',counted)
    with verification_transaction() as tx:
        for _ in range(3):u._entry(path);u._entry(tmp_path)
    assert len(reads)==6 and tx.stats['hits']==0
    outside=tmp_path/'outside';outside.write_bytes(b'a')
    assert u._entry(outside)['sha256']!=u._entry(path).get('sha256')
    old=u._entry(outside);outside.write_bytes(b'b');assert u._entry(outside)!=old

def test_same_file_different_expected_prefix_not_hidden_by_cached_entry(tmp_path):
    path=tmp_path/'e';path.write_bytes(b'good');prefix={'e':u._entry(path)}
    with verification_transaction():
        u._check_prefix(tmp_path,prefix)
        prefix['e']['sha256']='0'*64
        with pytest.raises(Exception,match='prefix_changed'):u._check_prefix(tmp_path,prefix)
