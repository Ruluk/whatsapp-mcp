import sqlite3
from datetime import datetime
from dataclasses import dataclass
from typing import Optional, List, Tuple
import os.path
import requests
import json
import audio

MESSAGES_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'whatsapp-bridge', 'store', 'messages.db')
WHATSAPP_API_BASE_URL = "http://localhost:8080/api"

def resolve_related_jids(identifier: str) -> tuple[str, set[str]]:
    with _connect() as conn:
        mappings = _load_lid_mapping(conn.cursor())
    return _resolve_related_jids(identifier, mappings)

def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    return sqlite3.connect(db_path or MESSAGES_DB_PATH)

def _jid_variants(jid: str) -> set[str]:
    variants = {jid}
    if "@" in jid:
        variants.add(jid.split("@", 1)[0])
    return variants

def _load_lid_mapping(cursor: sqlite3.Cursor) -> list[tuple[str, str]]:
    try:
        cursor.execute("SELECT lid_jid, pn_jid FROM lid_mapping")
    except sqlite3.OperationalError as error:
        if "no such table: lid_mapping" in str(error):
            return []
        raise
    return cursor.fetchall()

def _normalize_identifier(identifier: str) -> str:
    identifier = identifier.strip()
    if "@" in identifier:
        return identifier
    phone_number = "".join(character for character in identifier if character.isdigit())
    return f"{phone_number}@s.whatsapp.net"

def _resolve_related_jids(identifier: str, mappings: list[tuple[str, str]]) -> tuple[str, set[str]]:
    normalized_identifier = _normalize_identifier(identifier)
    if normalized_identifier.endswith("@g.us"):
        return normalized_identifier, {normalized_identifier}

    canonical_jid = normalized_identifier
    for lid_jid, pn_jid in mappings:
        if normalized_identifier in _jid_variants(lid_jid) | _jid_variants(pn_jid):
            canonical_jid = pn_jid
            break

    related_jids = _jid_variants(canonical_jid)
    for lid_jid, pn_jid in mappings:
        if pn_jid == canonical_jid:
            related_jids.update(_jid_variants(lid_jid))
    return canonical_jid, related_jids

@dataclass
class Message:
    timestamp: datetime
    sender: str
    content: str
    is_from_me: bool
    chat_jid: str
    id: str
    chat_name: Optional[str] = None
    media_type: Optional[str] = None

@dataclass
class Chat:
    jid: str
    name: Optional[str]
    last_message_time: Optional[datetime]
    last_message: Optional[str] = None
    last_sender: Optional[str] = None
    last_is_from_me: Optional[bool] = None

    @property
    def is_group(self) -> bool:
        """Determine if chat is a group based on JID pattern."""
        return self.jid.endswith("@g.us")

@dataclass
class Contact:
    phone_number: str
    name: Optional[str]
    jid: str

@dataclass
class MessageContext:
    message: Message
    before: List[Message]
    after: List[Message]

def _message_from_row(row) -> Message:
    return Message(
        timestamp=datetime.fromisoformat(row[0]),
        sender=row[1],
        chat_name=row[2],
        content=row[3],
        is_from_me=row[4],
        chat_jid=row[5],
        id=row[6],
        media_type=row[7],
    )

def _chat_from_row(row, canonical_jid: Optional[str] = None, include_last_message: bool = True) -> Chat:
    return Chat(
        jid=canonical_jid or row[0],
        name=row[1],
        last_message_time=datetime.fromisoformat(row[2]) if row[2] else None,
        last_message=row[3] if include_last_message else None,
        last_sender=row[4] if include_last_message else None,
        last_is_from_me=row[5] if include_last_message else None,
    )

def _fetch_chats(cursor: sqlite3.Cursor, where_clause: str = "", params=(), include_last_message: bool = True) -> list[Chat]:
    query = """
        SELECT c.jid, c.name, c.last_message_time,
               m.content, m.sender, m.is_from_me
        FROM chats c
        LEFT JOIN messages m ON m.rowid = (
            SELECT latest.rowid
            FROM messages latest
            WHERE latest.chat_jid = c.jid
            ORDER BY latest.timestamp DESC, latest.id DESC
            LIMIT 1
        )
    """
    if where_clause:
        query += f" WHERE {where_clause}"
    cursor.execute(query, params)
    return [_chat_from_row(row, include_last_message=include_last_message) for row in cursor.fetchall()]

def _full_jids(related_jids: set[str]) -> list[str]:
    return sorted(jid for jid in related_jids if "@" in jid)

def _merge_chats(chats: list[Chat], mappings: list[tuple[str, str]]) -> list[Chat]:
    merged = {}
    sources = {}
    for chat in sorted(chats, key=lambda item: item.jid):
        canonical_jid, _ = _resolve_related_jids(chat.jid, mappings)
        current = merged.get(canonical_jid)
        if current is None or _prefer_chat(chat, chat.jid, current, sources[canonical_jid], canonical_jid):
            preferred_name = current.name if current else None
            merged[canonical_jid] = Chat(
                jid=canonical_jid,
                name=preferred_name or chat.name,
                last_message_time=chat.last_message_time,
                last_message=chat.last_message,
                last_sender=chat.last_sender,
                last_is_from_me=chat.last_is_from_me,
            )
            sources[canonical_jid] = chat.jid
        if chat.jid == canonical_jid and chat.name:
            merged[canonical_jid].name = chat.name
    return list(merged.values())

def _prefer_chat(candidate: Chat, candidate_source: str, current: Chat, current_source: str, canonical_jid: str) -> bool:
    candidate_time = candidate.last_message_time or datetime.min
    current_time = current.last_message_time or datetime.min
    if candidate_time != current_time:
        return candidate_time > current_time
    if (candidate_source == canonical_jid) != (current_source == canonical_jid):
        return candidate_source == canonical_jid
    return candidate_source < current_source

def _sort_chats(chats: list[Chat], sort_by: str = "last_active") -> list[Chat]:
    chats = sorted(chats, key=lambda chat: chat.jid)
    if sort_by == "last_active":
        chats.sort(key=lambda chat: chat.last_message_time or datetime.min, reverse=True)
    else:
        chats.sort(key=lambda chat: (chat.name or "").casefold())
    return chats

def get_sender_name(sender_jid: str) -> str:
    try:
        conn = _connect()
        cursor = conn.cursor()
        
        # First try matching by exact JID
        cursor.execute("""
            SELECT name
            FROM chats
            WHERE jid = ?
            LIMIT 1
        """, (sender_jid,))
        
        result = cursor.fetchone()
        
        # If no result, try looking for the number within JIDs
        if not result:
            # Extract the phone number part if it's a JID
            if '@' in sender_jid:
                phone_part = sender_jid.split('@')[0]
            else:
                phone_part = sender_jid
                
            cursor.execute("""
                SELECT name
                FROM chats
                WHERE jid LIKE ?
                LIMIT 1
            """, (f"%{phone_part}%",))
            
            result = cursor.fetchone()
        
        if result and result[0]:
            return result[0]
        else:
            return sender_jid
        
    except sqlite3.Error as e:
        print(f"Database error while getting sender name: {e}")
        return sender_jid
    finally:
        if 'conn' in locals():
            conn.close()

def format_message(message: Message, show_chat_info: bool = True) -> None:
    """Print a single message with consistent formatting."""
    output = ""
    
    if show_chat_info and message.chat_name:
        output += f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] Chat: {message.chat_name} "
    else:
        output += f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] "
        
    content_prefix = ""
    if hasattr(message, 'media_type') and message.media_type:
        content_prefix = f"[{message.media_type} - Message ID: {message.id} - Chat JID: {message.chat_jid}] "
    
    try:
        sender_name = get_sender_name(message.sender) if not message.is_from_me else "Me"
        output += f"From: {sender_name}: {content_prefix}{message.content}\n"
    except Exception as e:
        print(f"Error formatting message: {e}")
    return output

def format_messages_list(messages: List[Message], show_chat_info: bool = True) -> None:
    output = ""
    if not messages:
        output += "No messages to display."
        return output
    
    for message in messages:
        output += format_message(message, show_chat_info)
    return output

def list_messages(
    after: Optional[str] = None,
    before: Optional[str] = None,
    sender_phone_number: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1
) -> List[Message]:
    """Get messages matching the specified criteria with optional context."""
    try:
        conn = _connect()
        cursor = conn.cursor()
        mappings = _load_lid_mapping(cursor)
        cursor.execute("SELECT jid, name FROM chats")
        chat_names = dict(cursor.fetchall())
        
        # Build base query
        query_parts = ["SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type FROM messages"]
        query_parts.append("JOIN chats ON messages.chat_jid = chats.jid")
        where_clauses = []
        params = []
        
        # Add filters
        if after:
            try:
                after = datetime.fromisoformat(after)
            except ValueError:
                raise ValueError(f"Invalid date format for 'after': {after}. Please use ISO-8601 format.")
            
            where_clauses.append("messages.timestamp > ?")
            params.append(after)

        if before:
            try:
                before = datetime.fromisoformat(before)
            except ValueError:
                raise ValueError(f"Invalid date format for 'before': {before}. Please use ISO-8601 format.")
            
            where_clauses.append("messages.timestamp < ?")
            params.append(before)

        if sender_phone_number:
            _, related_jids = _resolve_related_jids(sender_phone_number, mappings)
            sender_jids = sorted(related_jids)
            placeholders = ", ".join("?" for _ in sender_jids)
            where_clauses.append(f"messages.sender IN ({placeholders})")
            params.extend(sender_jids)
            
        if chat_jid:
            _, related_jids = _resolve_related_jids(chat_jid, mappings)
            chat_jids = _full_jids(related_jids)
            placeholders = ", ".join("?" for _ in chat_jids)
            where_clauses.append(f"messages.chat_jid IN ({placeholders})")
            params.extend(chat_jids)
            
        if query:
            where_clauses.append("LOWER(messages.content) LIKE LOWER(?)")
            params.append(f"%{query}%")
            
        if where_clauses:
            query_parts.append("WHERE " + " AND ".join(where_clauses))
            
        # Add pagination
        offset = page * limit
        query_parts.append("ORDER BY messages.timestamp DESC")
        query_parts.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        
        cursor.execute(" ".join(query_parts), tuple(params))
        messages = cursor.fetchall()
        
        result = []
        for msg in messages:
            message = _message_from_row(msg)
            canonical_jid, _ = _resolve_related_jids(message.chat_jid, mappings)
            message.chat_jid = canonical_jid
            message.chat_name = chat_names.get(canonical_jid) or message.chat_name
            result.append(message)
            
        if include_context and result:
            # Add context for each message
            messages_with_context = []
            for msg in result:
                context = get_message_context(msg.id, context_before, context_after)
                messages_with_context.extend(context.before)
                messages_with_context.append(context.message)
                messages_with_context.extend(context.after)
            
            return format_messages_list(messages_with_context, show_chat_info=True)
            
        # Format and display messages without context
        return format_messages_list(result, show_chat_info=True)    
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_message_context(
    message_id: str,
    before: int = 5,
    after: int = 5
) -> MessageContext:
    """Get context around a specific message."""
    try:
        conn = _connect()
        cursor = conn.cursor()
        
        # Get the target message first
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.id = ?
        """, (message_id,))
        msg_data = cursor.fetchone()
        
        if not msg_data:
            raise ValueError(f"Message with ID {message_id} not found")
        target_message = _message_from_row(msg_data)
        mappings = _load_lid_mapping(cursor)
        _, related_jids = _resolve_related_jids(target_message.chat_jid, mappings)
        chat_jids = _full_jids(related_jids)
        placeholders = ", ".join("?" for _ in chat_jids)
        
        # Get messages before
        cursor.execute(f"""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid IN ({placeholders}) AND messages.timestamp < ?
            ORDER BY messages.timestamp DESC
            LIMIT ?
        """, (*chat_jids, msg_data[0], before))
        before_messages = [_message_from_row(msg) for msg in cursor.fetchall()]
        
        # Get messages after
        cursor.execute(f"""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid IN ({placeholders}) AND messages.timestamp > ?
            ORDER BY messages.timestamp ASC
            LIMIT ?
        """, (*chat_jids, msg_data[0], after))
        after_messages = [_message_from_row(msg) for msg in cursor.fetchall()]
        
        return MessageContext(
            message=target_message,
            before=before_messages,
            after=after_messages
        )
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def list_chats(
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active"
) -> List[Chat]:
    """Get chats matching the specified criteria."""
    try:
        conn = _connect()
        cursor = conn.cursor()
        mappings = _load_lid_mapping(cursor)
        chats = _merge_chats(_fetch_chats(cursor, include_last_message=include_last_message), mappings)

        if query:
            normalized_query = query.casefold()
            chats = [
                chat for chat in chats
                if normalized_query in (chat.name or "").casefold() or normalized_query in chat.jid.casefold()
            ]

        chats = _sort_chats(chats, sort_by)
        offset = page * limit
        return chats[offset:offset + limit]
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def search_contacts(query: str) -> List[Contact]:
    """Search contacts by name or phone number."""
    try:
        conn = _connect()
        cursor = conn.cursor()
        mappings = _load_lid_mapping(cursor)
        chats = _merge_chats(_fetch_chats(cursor, include_last_message=False), mappings)
        normalized_query = query.casefold()
        contacts = [
            Contact(phone_number=chat.jid.split('@')[0], name=chat.name, jid=chat.jid)
            for chat in chats
            if not chat.is_group
            and (normalized_query in (chat.name or "").casefold() or normalized_query in chat.jid.casefold())
        ]
        return sorted(contacts, key=lambda contact: ((contact.name or "").casefold(), contact.jid))[:50]
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> List[Chat]:
    """Get all chats involving the contact.
    
    Args:
        jid: The contact's JID to search for
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
    """
    try:
        conn = _connect()
        cursor = conn.cursor()
        mappings = _load_lid_mapping(cursor)
        _, related_jids = _resolve_related_jids(jid, mappings)
        chat_jids = _full_jids(related_jids)
        sender_jids = sorted(related_jids)
        chat_placeholders = ", ".join("?" for _ in chat_jids)
        sender_placeholders = ", ".join("?" for _ in sender_jids)
        where_clause = f"c.jid IN ({chat_placeholders}) OR EXISTS (SELECT 1 FROM messages contact_message WHERE contact_message.chat_jid = c.jid AND contact_message.sender IN ({sender_placeholders}))"
        chats = _fetch_chats(cursor, where_clause, (*chat_jids, *sender_jids))
        chats = _sort_chats(_merge_chats(chats, mappings))
        offset = page * limit
        return chats[offset:offset + limit]
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_last_interaction(jid: str) -> str:
    """Get most recent message involving the contact."""
    try:
        conn = _connect()
        cursor = conn.cursor()
        mappings = _load_lid_mapping(cursor)
        canonical_jid, related_jids = _resolve_related_jids(jid, mappings)
        chat_jids = _full_jids(related_jids)
        sender_jids = sorted(related_jids)
        chat_placeholders = ", ".join("?" for _ in chat_jids)
        sender_placeholders = ", ".join("?" for _ in sender_jids)

        cursor.execute(f"""
            SELECT 
                m.timestamp,
                m.sender,
                c.name,
                m.content,
                m.is_from_me,
                c.jid,
                m.id,
                m.media_type
            FROM messages m
            JOIN chats c ON m.chat_jid = c.jid
            WHERE m.sender IN ({sender_placeholders}) OR c.jid IN ({chat_placeholders})
            ORDER BY m.timestamp DESC, m.id DESC
            LIMIT 1
        """, (*sender_jids, *chat_jids))
        
        msg_data = cursor.fetchone()
        
        if not msg_data:
            return None
            
        message = Message(
            timestamp=datetime.fromisoformat(msg_data[0]),
            sender=msg_data[1],
            chat_name=msg_data[2],
            content=msg_data[3],
            is_from_me=msg_data[4],
            chat_jid=canonical_jid,
            id=msg_data[6],
            media_type=msg_data[7]
        )
        
        return format_message(message)
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()


def get_chat(chat_jid: str, include_last_message: bool = True) -> Optional[Chat]:
    """Get chat metadata by JID."""
    try:
        conn = _connect()
        cursor = conn.cursor()
        mappings = _load_lid_mapping(cursor)
        canonical_jid, related_jids = _resolve_related_jids(chat_jid, mappings)
        full_jids = _full_jids(related_jids)
        placeholders = ", ".join("?" for _ in full_jids)
        chats = _fetch_chats(
            cursor,
            f"c.jid IN ({placeholders})",
            full_jids,
            include_last_message,
        )
        merged_chats = _merge_chats(chats, mappings)
        return next((chat for chat in merged_chats if chat.jid == canonical_jid), None)
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()


def get_direct_chat_by_contact(sender_phone_number: str) -> Optional[Chat]:
    """Get chat metadata by sender phone number."""
    return get_chat(sender_phone_number)

def send_message(recipient: str, message: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "message": message,
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_file(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        if not os.path.isfile(media_path):
            return False, f"Media file not found: {media_path}"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_audio_message(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        if not os.path.isfile(media_path):
            return False, f"Media file not found: {media_path}"

        if not media_path.endswith(".ogg"):
            try:
                media_path = audio.convert_to_opus_ogg_temp(media_path)
            except Exception as e:
                return False, f"Error converting file to opus ogg. You likely need to install ffmpeg: {str(e)}"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def download_media(message_id: str, chat_jid: str) -> Optional[str]:
    """Download media from a message and return the local file path.
    
    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message
    
    Returns:
        The local file path if download was successful, None otherwise
    """
    try:
        url = f"{WHATSAPP_API_BASE_URL}/download"
        payload = {
            "message_id": message_id,
            "chat_jid": chat_jid
        }
        
        response = requests.post(url, json=payload)
        
        if response.status_code == 200:
            result = response.json()
            if result.get("success", False):
                path = result.get("path")
                print(f"Media downloaded successfully: {path}")
                return path
            else:
                print(f"Download failed: {result.get('message', 'Unknown error')}")
                return None
        else:
            print(f"Error: HTTP {response.status_code} - {response.text}")
            return None
            
    except requests.RequestException as e:
        print(f"Request error: {str(e)}")
        return None
    except json.JSONDecodeError:
        print(f"Error parsing response: {response.text}")
        return None
    except Exception as e:
        print(f"Unexpected error: {str(e)}")
        return None
