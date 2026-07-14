from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from document_store import can_read_asset, register_document, soft_delete_document
from models import Base, DocumentGrant, User


def test_owner_share_and_independent_same_file_entries(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        alice = User(username="alice", display_name="Alice")
        bob = User(username="bob", display_name="Bob")
        db.add_all([alice, bob]); db.flush()
        path = tmp_path / "same.pdf"; path.write_bytes(b"pdf")
        alice_doc, reused = register_document(db, alice, "a.pdf", "a" * 64, 3, path)
        assert reused is False and can_read_asset(db, alice, alice_doc.asset_id)
        assert not can_read_asset(db, bob, alice_doc.asset_id)
        db.add(DocumentGrant(asset_id=alice_doc.asset_id, grantee_id=bob.id, granted_by_id=alice.id)); db.flush()
        assert can_read_asset(db, bob, alice_doc.asset_id)
        bob_doc, reused = register_document(db, bob, "copy.pdf", "a" * 64, 3, path)
        assert reused is True and bob_doc.id != alice_doc.id
        soft_delete_document(db, alice, alice_doc)
        assert can_read_asset(db, bob, bob_doc.asset_id)
