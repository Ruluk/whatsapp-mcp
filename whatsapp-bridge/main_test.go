package main

import (
	"os"
	"testing"

	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
)

func TestBackfillLIDMappingsResolvesStoredLIDsIdempotently(t *testing.T) {
	messageStore := newTestMessageStore(t)
	seedBackfillCandidates(t, messageStore)

	phoneJIDs := map[string]types.JID{
		"24872239521802@lid": types.NewJID("573126592020", types.DefaultUserServer),
		"56473829105647@lid": types.NewJID("573001112233", types.DefaultUserServer),
	}
	resolve := func(lid types.JID) (types.JID, bool) {
		phoneJID, found := phoneJIDs[lid.String()]
		return phoneJID, found
	}

	backfillLIDMappings(messageStore, resolve, waLog.Noop)
	backfillLIDMappings(messageStore, resolve, waLog.Noop)

	gotMappings := readLIDMappings(t, messageStore)
	wantMappings := map[string]string{
		"24872239521802@lid": "573126592020@s.whatsapp.net",
		"56473829105647@lid": "573001112233@s.whatsapp.net",
	}
	if len(gotMappings) != len(wantMappings) {
		t.Fatalf("expected %d mappings after repeated backfill, got %d", len(wantMappings), len(gotMappings))
	}
	for lidJID, wantPhoneJID := range wantMappings {
		if gotMappings[lidJID] != wantPhoneJID {
			t.Errorf("expected %s to map to %s, got %s", lidJID, wantPhoneJID, gotMappings[lidJID])
		}
	}
}

func readLIDMappings(t *testing.T, messageStore *MessageStore) map[string]string {
	t.Helper()

	rows, err := messageStore.db.Query("SELECT lid_jid, pn_jid FROM lid_mapping")
	if err != nil {
		t.Fatalf("query LID mappings: %v", err)
	}
	defer rows.Close()

	mappings := make(map[string]string)
	for rows.Next() {
		var lidJID, phoneJID string
		if err := rows.Scan(&lidJID, &phoneJID); err != nil {
			t.Fatalf("scan LID mapping: %v", err)
		}
		mappings[lidJID] = phoneJID
	}
	if err := rows.Err(); err != nil {
		t.Fatalf("iterate LID mappings: %v", err)
	}
	return mappings
}

func seedBackfillCandidates(t *testing.T, messageStore *MessageStore) {
	t.Helper()

	for _, jid := range []string{
		"24872239521802@lid",
		"10293847561029@lid",
		"573126592020@s.whatsapp.net",
		"120363012345678901@g.us",
	} {
		if _, err := messageStore.db.Exec(
			"INSERT INTO chats (jid, name) VALUES (?, ?)", jid, jid,
		); err != nil {
			t.Fatalf("seed chat %s: %v", jid, err)
		}
	}
	if _, err := messageStore.db.Exec(
		"INSERT INTO messages (id, chat_jid, sender) VALUES (?, ?, ?)",
		"message-1", "120363012345678901@g.us", "56473829105647",
	); err != nil {
		t.Fatalf("seed LID sender: %v", err)
	}
}

func TestNewMessageStoreCreatesLIDMappingTable(t *testing.T) {
	messageStore := newTestMessageStore(t)

	var tableName string
	err := messageStore.db.QueryRow(
		"SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'lid_mapping'",
	).Scan(&tableName)
	if err != nil {
		t.Fatalf("query lid_mapping schema: %v", err)
	}
	if tableName != "lid_mapping" {
		t.Fatalf("expected lid_mapping table, got %q", tableName)
	}
}

func TestStoreLIDMappingInsertsAndReplacesMapping(t *testing.T) {
	messageStore := newTestMessageStore(t)

	if err := messageStore.StoreLIDMapping(
		"24872239521802@lid",
		"573126592020@s.whatsapp.net",
	); err != nil {
		t.Fatalf("store initial LID mapping: %v", err)
	}
	if err := messageStore.StoreLIDMapping(
		"24872239521802@lid",
		"573001112233@s.whatsapp.net",
	); err != nil {
		t.Fatalf("replace LID mapping: %v", err)
	}

	var phoneJID string
	var count int
	err := messageStore.db.QueryRow(
		"SELECT pn_jid, COUNT(*) FROM lid_mapping WHERE lid_jid = ?",
		"24872239521802@lid",
	).Scan(&phoneJID, &count)
	if err != nil {
		t.Fatalf("query stored LID mapping: %v", err)
	}
	if phoneJID != "573001112233@s.whatsapp.net" {
		t.Fatalf("expected replacement phone JID, got %q", phoneJID)
	}
	if count != 1 {
		t.Fatalf("expected one mapping row, got %d", count)
	}
}

func TestRecordLIDMappingStoresOnlyLIDAndPhoneNumberPairs(t *testing.T) {
	testCases := []struct {
		name       string
		primary    types.JID
		alternate  types.JID
		wantLID    string
		wantPN     string
		wantStored bool
	}{
		{
			name:       "LID followed by phone number",
			primary:    types.NewJID("24872239521802", types.HiddenUserServer),
			alternate:  types.NewJID("573126592020", types.DefaultUserServer),
			wantLID:    "24872239521802@lid",
			wantPN:     "573126592020@s.whatsapp.net",
			wantStored: true,
		},
		{
			name:       "phone number followed by LID",
			primary:    types.NewJID("573126592020", types.DefaultUserServer),
			alternate:  types.NewJID("24872239521802", types.HiddenUserServer),
			wantLID:    "24872239521802@lid",
			wantPN:     "573126592020@s.whatsapp.net",
			wantStored: true,
		},
		{
			name:      "two phone numbers",
			primary:   types.NewJID("573126592020", types.DefaultUserServer),
			alternate: types.NewJID("573001112233", types.DefaultUserServer),
		},
		{
			name:      "two LIDs",
			primary:   types.NewJID("24872239521802", types.HiddenUserServer),
			alternate: types.NewJID("10293847561029", types.HiddenUserServer),
		},
		{
			name:      "empty alternate",
			primary:   types.NewJID("24872239521802", types.HiddenUserServer),
			alternate: types.EmptyJID,
		},
		{
			name:      "group and phone number",
			primary:   types.NewJID("120363012345678901", types.GroupServer),
			alternate: types.NewJID("573126592020", types.DefaultUserServer),
		},
	}

	for _, testCase := range testCases {
		t.Run(testCase.name, func(t *testing.T) {
			messageStore := newTestMessageStore(t)

			if err := recordLIDMapping(messageStore, testCase.primary, testCase.alternate); err != nil {
				t.Fatalf("record LID mapping: %v", err)
			}

			var count int
			if err := messageStore.db.QueryRow("SELECT COUNT(*) FROM lid_mapping").Scan(&count); err != nil {
				t.Fatalf("count LID mappings: %v", err)
			}
			if !testCase.wantStored {
				if count != 0 {
					t.Fatalf("expected no mapping, got %d", count)
				}
				return
			}

			if count != 1 {
				t.Fatalf("expected one mapping, got %d", count)
			}
			var lidJID, phoneJID string
			if err := messageStore.db.QueryRow(
				"SELECT lid_jid, pn_jid FROM lid_mapping",
			).Scan(&lidJID, &phoneJID); err != nil {
				t.Fatalf("query LID mapping: %v", err)
			}
			if lidJID != testCase.wantLID || phoneJID != testCase.wantPN {
				t.Fatalf("expected mapping %q -> %q, got %q -> %q", testCase.wantLID, testCase.wantPN, lidJID, phoneJID)
			}
		})
	}
}

func newTestMessageStore(t *testing.T) *MessageStore {
	t.Helper()

	workingDirectory, err := os.Getwd()
	if err != nil {
		t.Fatalf("get working directory: %v", err)
	}
	if err := os.Chdir(t.TempDir()); err != nil {
		t.Fatalf("change to temporary directory: %v", err)
	}
	t.Cleanup(func() {
		if err := os.Chdir(workingDirectory); err != nil {
			t.Errorf("restore working directory: %v", err)
		}
	})

	messageStore, err := NewMessageStore()
	if err != nil {
		t.Fatalf("create message store: %v", err)
	}
	t.Cleanup(func() {
		if err := messageStore.Close(); err != nil {
			t.Errorf("close message store: %v", err)
		}
	})

	return messageStore
}
