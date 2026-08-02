import sqlite3

import pytest

import whatsapp


@pytest.fixture
def messages_db(tmp_path, monkeypatch):
    db_path = tmp_path / "messages.db"
    with sqlite3.connect(db_path) as connection:
        connection.executescript("""
            CREATE TABLE chats (
                jid TEXT PRIMARY KEY,
                name TEXT,
                last_message_time TIMESTAMP
            );
            CREATE TABLE messages (
                id TEXT,
                chat_jid TEXT,
                sender TEXT,
                content TEXT,
                timestamp TIMESTAMP,
                is_from_me BOOLEAN,
                media_type TEXT,
                PRIMARY KEY (id, chat_jid)
            );
            CREATE TABLE lid_mapping (
                lid_jid TEXT PRIMARY KEY,
                pn_jid TEXT NOT NULL
            );
        """)
        connection.execute(
            "INSERT INTO lid_mapping (lid_jid, pn_jid) VALUES (?, ?)",
            ("24872239521802@lid", "573126592020@s.whatsapp.net"),
        )

    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(db_path))
    return db_path


@pytest.fixture
def split_thread_db(messages_db):
    with sqlite3.connect(messages_db) as connection:
        connection.execute(
            "INSERT INTO lid_mapping (lid_jid, pn_jid) VALUES (?, ?)",
            ("56473829105647@lid", "573126592020@s.whatsapp.net"),
        )
        connection.executemany(
            "INSERT INTO chats (jid, name, last_message_time) VALUES (?, ?, ?)",
            [
                ("573126592020@s.whatsapp.net", "Alice PN", "2026-08-01T10:00:00"),
                ("24872239521802@lid", "Alice LID", "2026-08-01T12:00:00"),
                ("56473829105647@lid", "Alice Device", "2026-08-01T11:00:00"),
                ("573001112233@s.whatsapp.net", "Bob", "2026-08-01T13:00:00"),
                ("120363012345678901@g.us", "Project Group", "2026-08-01T09:00:00"),
            ],
        )
        connection.executemany(
            """
            INSERT INTO messages
                (id, chat_jid, sender, content, timestamp, is_from_me, media_type)
            VALUES (?, ?, ?, ?, ?, ?, NULL)
            """,
            [
                ("pn-message", "573126592020@s.whatsapp.net", "573126592020", "phone-side", "2026-08-01T10:00:00", 1),
                ("lid-message", "24872239521802@lid", "24872239521802", "latest LID", "2026-08-01T12:00:00", 0),
                ("second-lid-message", "56473829105647@lid", "56473829105647", "second LID", "2026-08-01T11:00:00", 0),
                ("other-message", "573001112233@s.whatsapp.net", "573001112233", "other contact", "2026-08-01T13:00:00", 0),
                ("group-message", "120363012345678901@g.us", "573001112233", "group content", "2026-08-01T09:00:00", 0),
            ],
        )
    return messages_db


@pytest.mark.parametrize("identifier", ["573126592020", "24872239521802@lid"])
def test_resolve_related_jids_maps_phone_and_lid_to_same_identifiers(messages_db, identifier):
    canonical_jid, related_jids = whatsapp.resolve_related_jids(identifier)

    assert canonical_jid == "573126592020@s.whatsapp.net"
    assert related_jids == {
        "573126592020@s.whatsapp.net",
        "573126592020",
        "24872239521802@lid",
        "24872239521802",
    }


@pytest.mark.parametrize(
    "identifier",
    ["573126592020", "+57 312 659 2020", "573126592020@s.whatsapp.net"],
)
def test_resolve_related_jids_normalizes_phone_numbers(messages_db, identifier):
    canonical_jid, related_jids = whatsapp.resolve_related_jids(identifier)

    assert canonical_jid == "573126592020@s.whatsapp.net"
    assert "24872239521802@lid" in related_jids


def test_resolve_related_jids_falls_back_without_mapping(messages_db):
    with sqlite3.connect(messages_db) as connection:
        connection.execute("DELETE FROM lid_mapping")

    canonical_jid, related_jids = whatsapp.resolve_related_jids("573001112233")

    assert canonical_jid == "573001112233@s.whatsapp.net"
    assert related_jids == {"573001112233@s.whatsapp.net", "573001112233"}


def test_resolve_related_jids_passes_group_jids_through(messages_db):
    canonical_jid, related_jids = whatsapp.resolve_related_jids("120363012345678901@g.us")

    assert canonical_jid == "120363012345678901@g.us"
    assert related_jids == {"120363012345678901@g.us"}


def test_list_messages_combines_related_chat_and_sender_identifiers(split_thread_db):
    by_chat = whatsapp.list_messages(
        chat_jid="573126592020@s.whatsapp.net",
        include_context=False,
    )
    by_sender = whatsapp.list_messages(
        sender_phone_number="573126592020",
        include_context=False,
    )

    assert "other contact" not in by_chat
    assert by_chat.index("latest LID") < by_chat.index("second LID") < by_chat.index("phone-side")
    assert "Chat: Alice LID" not in by_chat
    assert "Chat: Alice Device" not in by_chat
    assert all(content in by_sender for content in ("latest LID", "second LID", "phone-side"))


def test_message_context_spans_related_threads(split_thread_db):
    context = whatsapp.get_message_context("second-lid-message", before=1, after=1)

    assert context.message.content == "second LID"
    assert [message.content for message in context.before] == ["phone-side"]
    assert [message.content for message in context.after] == ["latest LID"]


def test_contact_lookups_use_latest_related_thread_and_canonical_jid(split_thread_db):
    last_interaction = whatsapp.get_last_interaction("573126592020@s.whatsapp.net")
    chat = whatsapp.get_chat("573126592020@s.whatsapp.net")
    direct_chat = whatsapp.get_direct_chat_by_contact("573126592020")

    assert "latest LID" in last_interaction
    assert chat.jid == "573126592020@s.whatsapp.net"
    assert chat.last_message == "latest LID"
    assert direct_chat.jid == "573126592020@s.whatsapp.net"
    assert direct_chat.last_message == "latest LID"


def test_contact_and_global_listings_merge_related_threads(split_thread_db):
    contact_chats = whatsapp.get_contact_chats("573126592020@s.whatsapp.net")
    all_chats = whatsapp.list_chats(limit=20)
    contacts = whatsapp.search_contacts("Alice")

    assert [chat.jid for chat in contact_chats] == ["573126592020@s.whatsapp.net"]
    assert contact_chats[0].last_message == "latest LID"
    assert [chat.jid for chat in all_chats].count("573126592020@s.whatsapp.net") == 1
    assert "573001112233@s.whatsapp.net" in {chat.jid for chat in all_chats}
    assert next(chat for chat in all_chats if chat.jid == "573126592020@s.whatsapp.net").last_message == "latest LID"
    assert [contact.jid for contact in contacts] == ["573126592020@s.whatsapp.net"]


def test_group_chats_remain_unmerged(split_thread_db):
    group = whatsapp.get_chat("120363012345678901@g.us")

    assert group.jid == "120363012345678901@g.us"
    assert group.last_message == "group content"


def test_equal_timestamps_merge_deterministically_before_pagination(split_thread_db):
    with sqlite3.connect(split_thread_db) as connection:
        connection.execute(
            "UPDATE chats SET last_message_time = ? WHERE jid = ?",
            ("2026-08-01T12:00:00", "573126592020@s.whatsapp.net"),
        )
        connection.execute(
            "UPDATE messages SET timestamp = ? WHERE id = ?",
            ("2026-08-01T12:00:00", "pn-message"),
        )
        connection.execute(
            "UPDATE chats SET last_message_time = ? WHERE jid = ?",
            ("2026-08-01T08:00:00", "573001112233@s.whatsapp.net"),
        )
        connection.execute(
            "UPDATE messages SET timestamp = ? WHERE id = ?",
            ("2026-08-01T08:00:00", "other-message"),
        )

    first_page = whatsapp.list_chats(limit=1, page=0)
    second_page = whatsapp.list_chats(limit=1, page=1)

    assert len(first_page) == len(second_page) == 1
    assert first_page[0].jid == "573126592020@s.whatsapp.net"
    assert first_page[0].last_message == "phone-side"
    assert second_page[0].jid == "120363012345678901@g.us"