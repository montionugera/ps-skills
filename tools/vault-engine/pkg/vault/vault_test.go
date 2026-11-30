package vault

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

func setupTestVault(t *testing.T) string {
	tmp := t.TempDir()
	dirs := []string{
		"_inbox/human",
		"_inbox/agent/claude",
		"_inbox/agent/antigravity",
		"_archive/ideas",
		"_archive/projects",
		"_meta/schemas",
		"_meta/indexes",
		"_meta/locks",
		"_meta/events",
		"01_Ideas/boards",
		"02_Projects",
		"03_Areas/finance",
		"03_Areas/engineering",
		"04_Knowledge/sops",
	}
	for _, d := range dirs {
		if err := os.MkdirAll(filepath.Join(tmp, d), 0755); err != nil {
			t.Fatalf("failed to create fixture dir %s: %v", d, err)
		}
	}
	return tmp
}

func TestBC01_IngestAndIDAllocation(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)

	inboxFile := filepath.Join(root, "_inbox/human/quick-idea.md")
	content := `---
title: AI Invoice Matcher
impact: 4
effort: 2
area_ids: [area-finance]
---
Manual invoice matching takes 30 mins per batch.
`
	if err := os.WriteFile(inboxFile, []byte(content), 0644); err != nil {
		t.Fatalf("failed to write inbox file: %v", err)
	}

	assignedID, err := engine.IngestFile(inboxFile)
	if err != nil {
		t.Fatalf("ingest failed: %v", err)
	}

	if !strings.HasPrefix(assignedID, "IDEA-") {
		t.Errorf("expected ID starting with IDEA-, got %s", assignedID)
	}

	// Verify file moved to 01_Ideas
	matches, _ := filepath.Glob(filepath.Join(root, "01_Ideas", assignedID+"*.md"))
	if len(matches) != 1 {
		t.Fatalf("expected exactly 1 idea file, found %d", len(matches))
	}

	// Verify index updated
	indexPath := filepath.Join(root, "_meta/indexes/ideas.jsonl")
	indexBytes, err := os.ReadFile(indexPath)
	if err != nil {
		t.Fatalf("failed to read ideas index: %v", err)
	}
	if !strings.Contains(string(indexBytes), assignedID) {
		t.Errorf("ideas index does not contain %s", assignedID)
	}
}

func TestBC02_FrontmatterSchemaValidation(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)

	// Valid idea
	validFM := map[string]interface{}{
		"schema":  "idea/v1",
		"id":      "IDEA-2026-000001",
		"kind":    "idea",
		"title":   "Valid Idea",
		"status":  "triage",
		"impact":  4,
		"effort":  2,
		"created": "2026-09-27",
		"updated": "2026-09-27",
	}
	errs := engine.ValidateFrontmatter(validFM)
	if len(errs) != 0 {
		t.Errorf("expected 0 errors for valid frontmatter, got: %v", errs)
	}

	// Invalid: impact out of bounds (6) and invalid status
	invalidFM := map[string]interface{}{
		"schema": "idea/v1",
		"id":     "IDEA-2026-000002",
		"kind":   "idea",
		"title":  "Invalid Idea",
		"status": "flying",
		"impact": 6,
	}
	errs = engine.ValidateFrontmatter(invalidFM)
	if len(errs) < 2 {
		t.Errorf("expected at least 2 errors for invalid frontmatter, got %d: %v", len(errs), errs)
	}
}

func TestBC03_AtomicLockContention(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)

	recordID := "IDEA-2026-000001"
	concurrency := 50

	var successCount int32
	var failCount int32
	var wg sync.WaitGroup

	for i := 0; i < concurrency; i++ {
		wg.Add(1)
		go func(agentNum int) {
			defer wg.Done()
			agentName := fmt.Sprintf("agent-%d", agentNum)
			ctx, err := engine.AcquireLock(recordID, agentName, "triage")
			if err == nil {
				atomic.AddInt32(&successCount, 1)
				// Do not release immediately to ensure contention
				_ = ctx
			} else {
				atomic.AddInt32(&failCount, 1)
			}
		}(i)
	}

	wg.Wait()

	if successCount != 1 {
		t.Fatalf("expected EXACTLY 1 lock acquisition, got %d", successCount)
	}
	if failCount != int32(concurrency-1) {
		t.Fatalf("expected %d failed lock attempts due to contention, got %d", concurrency-1, failCount)
	}
}

func TestBC04_AtomicMutationAndAuditEvents(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)

	// Pre-create idea
	ideaPath := filepath.Join(root, "01_Ideas/IDEA-2026-000001--billing.md")
	content := `---
schema: idea/v1
id: IDEA-2026-000001
kind: idea
title: Billing Tool
status: triage
impact: 3
effort: 3
created: 2026-09-27
updated: 2026-09-27
---
Body text.
`
	_ = os.WriteFile(ideaPath, []byte(content), 0644)

	// Acquire lock and mutate
	lockCtx, err := engine.AcquireLock("IDEA-2026-000001", "agent-olivier", "set-candidate")
	if err != nil {
		t.Fatalf("failed to acquire lock: %v", err)
	}

	err = engine.MutateNote("IDEA-2026-000001", lockCtx, map[string]interface{}{
		"status": "candidate",
		"impact": 5,
	}, "agent-olivier")
	if err != nil {
		t.Fatalf("mutation failed: %v", err)
	}

	// Verify file updated
	updatedBytes, _ := os.ReadFile(ideaPath)
	fm, _, _ := engine.ParseMarkdown(string(updatedBytes))
	if fm["status"] != "candidate" {
		t.Errorf("expected status 'candidate', got %v", fm["status"])
	}

	// Verify event logged in _meta/events/
	events, _ := filepath.Glob(filepath.Join(root, "_meta/events/*/*/*.json"))
	if len(events) != 1 {
		t.Fatalf("expected 1 audit event file, got %d", len(events))
	}
}

func TestBC05_AreaRollupAndColdArchive(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)

	// Create project under area
	projDir := filepath.Join(root, "02_Projects/PROJ-billing-v2")
	_ = os.MkdirAll(projDir, 0755)
	projFile := filepath.Join(projDir, "Project Hub.md")
	projContent := `---
schema: project/v1
id: PROJ-billing-v2
kind: project
title: Automated Billing v2
status: active
owner: pasit
target_date: 2026-12-31
area_ids: [area-finance]
---
# Project Hub
`
	_ = os.WriteFile(projFile, []byte(projContent), 0644)

	projs, err := engine.GetProjectsForArea("area-finance")
	if err != nil {
		t.Fatalf("get projects for area failed: %v", err)
	}
	if len(projs) != 1 {
		t.Fatalf("expected 1 project for area-finance, got %d", len(projs))
	}

	// Create idea and archive it
	ideaPath := filepath.Join(root, "01_Ideas/IDEA-2026-000099--old-auth.md")
	ideaContent := `---
schema: idea/v1
id: IDEA-2026-000099
kind: idea
title: Old Auth Flow
status: rejected
created: 2026-09-01
updated: 2026-09-01
---
Old auth flow.
`
	_ = os.WriteFile(ideaPath, []byte(ideaContent), 0644)

	archivedPath, err := engine.ArchiveRecord("IDEA-2026-000099", "idea")
	if err != nil {
		t.Fatalf("archive record failed: %v", err)
	}

	if !strings.Contains(archivedPath, "_archive/ideas") {
		t.Errorf("expected path in _archive/ideas, got %s", archivedPath)
	}

	// Verify wikilink integrity
	if !engine.VerifyWikilink("IDEA-2026-000099--old-auth") {
		t.Errorf("expected wikilink to resolve after archiving")
	}
}

func TestCommitUpdatesArrayFrontmatter(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)
	inboxFile := filepath.Join(root, "_inbox/human/array-idea.md")
	if err := os.WriteFile(inboxFile, []byte("---\ntitle: Array test\ntags: [probation, auto-distilled]\n---\nBody"), 0644); err != nil {
		t.Fatal(err)
	}
	id, err := engine.IngestFile(inboxFile)
	if err != nil {
		t.Fatal(err)
	}
	env, err := engine.ReadRecord(id)
	if err != nil {
		t.Fatal(err)
	}
	if err := engine.CommitRecord(CommitRequest{RecordID: id, ExpectedSHA256: env.SHA256, Actor: "test", Updates: map[string]interface{}{"tags": []interface{}{"auto-distilled"}}}); err != nil {
		t.Fatal(err)
	}
	updated, err := engine.ReadRecord(id)
	if err != nil {
		t.Fatal(err)
	}
	if fmt.Sprint(updated.Frontmatter["tags"]) != "[auto-distilled]" {
		t.Fatalf("tags: %v", updated.Frontmatter["tags"])
	}
}

func TestBC08_OptimisticConcurrencyCommit(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)

	// Ingest raw idea
	inboxFile := filepath.Join(root, "_inbox/human/occ-idea.md")
	_ = os.WriteFile(inboxFile, []byte("---\ntitle: OCC Test\n---\nBody"), 0644)
	id, err := engine.IngestFile(inboxFile)
	if err != nil {
		t.Fatalf("ingest failed: %v", err)
	}

	// Read initial envelope
	env, err := engine.ReadRecord(id)
	if err != nil {
		t.Fatalf("read record failed: %v", err)
	}

	// 1. Commit with matching expected SHA -> should succeed
	err = engine.CommitRecord(CommitRequest{
		RecordID:       id,
		ExpectedSHA256: env.SHA256,
		Updates: map[string]interface{}{
			"status": "candidate",
			"impact": 5,
		},
		Actor:          "agent-olivier",
		IdempotencyKey: "test-attempt-1",
		Reason:         "score-promoted",
	})
	if err != nil {
		t.Fatalf("expected commit to succeed, got %v", err)
	}

	// 2. Commit with old expected SHA -> should reject with conflict
	err = engine.CommitRecord(CommitRequest{
		RecordID:       id,
		ExpectedSHA256: env.SHA256, // Stale hash!
		Updates: map[string]interface{}{
			"status": "committed",
		},
		Actor:  "agent-bestie",
		Reason: "stale-write",
	})
	if err == nil || !strings.Contains(err.Error(), "conflict") {
		t.Fatalf("expected conflict error for stale hash, got %v", err)
	}
}

func TestBC09_KnowledgeValidationAndPublishing(t *testing.T) {
	tempDir, err := os.MkdirTemp("", "vault-knowledge-test-*")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(tempDir)

	engine := NewVaultEngine(tempDir)

	// 1. Validation test - valid
	validFM := map[string]interface{}{
		"schema": "knowledge/v1",
		"id":     "THESIS-streaming-concurrency",
		"kind":   "thesis",
		"title":  "Streaming Concurrency",
		"status": "active",
	}
	errs := engine.ValidateFrontmatter(validFM)
	if len(errs) > 0 {
		t.Fatalf("expected valid frontmatter, got errs: %v", errs)
	}

	// 2. Validation test - invalid id & status
	invalidFM := map[string]interface{}{
		"schema": "knowledge/v1",
		"id":     "invalid-id",
		"kind":   "thesis",
		"title":  "Bad ID",
		"status": "bogus-status",
	}
	errs = engine.ValidateFrontmatter(invalidFM)
	if len(errs) != 2 {
		t.Fatalf("expected 2 validation errors, got %d: %v", len(errs), errs)
	}

	// 3. Publish knowledge note
	draftPath := filepath.Join(tempDir, "draft-thesis.md")
	draftContent := `---
kind: thesis
title: Low Latency Voice Invariants
status: active
---

# Low Latency Voice Invariants
Here are the durable invariants.
`
	if err := os.WriteFile(draftPath, []byte(draftContent), 0644); err != nil {
		t.Fatal(err)
	}

	assignedID, err := engine.PublishKnowledge(draftPath, "thesis", "agent-olivier")
	if err != nil {
		t.Fatalf("expected PublishKnowledge to succeed, got %v", err)
	}
	if !strings.HasPrefix(assignedID, "THESIS-") {
		t.Errorf("expected THESIS- prefix, got %s", assignedID)
	}

	// Verify file was published in 04_Knowledge/theses/
	publishedPath := filepath.Join(tempDir, "04_Knowledge", "theses", "draft-thesis.md")
	if _, err := os.Stat(publishedPath); err != nil {
		t.Fatalf("expected published file at %s, got error: %v", publishedPath, err)
	}

	// Verify index entry was generated
	indexPath := filepath.Join(tempDir, "_meta", "indexes", "knowledge.jsonl")
	indexBytes, err := os.ReadFile(indexPath)
	if err != nil || !strings.Contains(string(indexBytes), assignedID) {
		t.Fatalf("expected knowledge.jsonl to contain %s, got: %s", assignedID, string(indexBytes))
	}
}

func TestBC10_UniversalReadRecord(t *testing.T) {
	tempDir, err := os.MkdirTemp("", "vault-read-record-test-*")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(tempDir)

	engine := NewVaultEngine(tempDir)

	// Setup Project
	projDir := filepath.Join(tempDir, "02_Projects", "PROJ-hud-assistant")
	if err := os.MkdirAll(projDir, 0755); err != nil {
		t.Fatal(err)
	}
	projHub := filepath.Join(projDir, "Project Hub.md")
	projContent := `---
schema: project/v1
id: PROJ-hud-assistant
kind: project
title: HUD Assistant
status: active
owner: pasit
target_date: "2026-12-01"
---

# HUD Assistant
`
	if err := os.WriteFile(projHub, []byte(projContent), 0644); err != nil {
		t.Fatal(err)
	}

	// Read project via ReadRecord
	env, err := engine.ReadRecord("PROJ-hud-assistant")
	if err != nil {
		t.Fatalf("expected ReadRecord to find PROJ-hud-assistant, got %v", err)
	}
	if env.RecordID != "PROJ-hud-assistant" {
		t.Errorf("expected record ID PROJ-hud-assistant, got %s", env.RecordID)
	}
	if env.Frontmatter["title"] != "HUD Assistant" {
		t.Errorf("expected title HUD Assistant, got %v", env.Frontmatter["title"])
	}
}

func TestBC11_SearchIndexes(t *testing.T) {
	tempDir, err := os.MkdirTemp("", "vault-search-test-*")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(tempDir)

	engine := NewVaultEngine(tempDir)

	// Publish a thesis
	draftPath := filepath.Join(tempDir, "draft-sop.md")
	draftContent := `---
kind: sop
title: Anti Mock Verification SOP
status: active
---

# Anti Mock Verification SOP
`
	if err := os.WriteFile(draftPath, []byte(draftContent), 0644); err != nil {
		t.Fatal(err)
	}
	_, err = engine.PublishKnowledge(draftPath, "process", "agent-olivier")
	if err != nil {
		t.Fatalf("failed to publish: %v", err)
	}

	// Search for "anti mock"
	results, err := engine.SearchIndexes("anti mock")
	if err != nil {
		t.Fatalf("SearchIndexes failed: %v", err)
	}
	if len(results) != 1 {
		t.Fatalf("expected 1 result, got %d", len(results))
	}
	if !strings.Contains(results[0].Title, "Anti Mock") {
		t.Errorf("unexpected search hit: %+v", results[0])
	}
}

func TestPublishKnowledgeRefusesExistingPathOrID(t *testing.T) {
	write := func(t *testing.T, path, content string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(content), 0644); err != nil {
			t.Fatal(err)
		}
	}
	original := "---\nid: KNOW-original\nkind: knowledge\ntitle: Original\nstatus: active\n---\n\nkeep me\n"
	for _, c := range []struct {
		name, file, content, extra string
		want                       error
	}{
		{"same path", "same-name.md", "---\nid: KNOW-fresh\nkind: knowledge\ntitle: Fresh\nstatus: active\n---\n\nnew\n", "", ErrExists},
		{"same id", "unique-name.md", "---\nid: KNOW-taken\nkind: knowledge\ntitle: Dup\nstatus: active\n---\n\nnew\n", "", ErrExists},
		{"same id other case", "unique-name.md", "---\nid: KNOW-cased\nkind: knowledge\ntitle: Dup\nstatus: active\n---\n\nnew\n",
			"---\nid: know-CASED\n---\nhuman note\n", ErrExists},
		{"unreadable note", "unique-name.md", "---\nid: KNOW-fresh\nkind: knowledge\ntitle: Fresh\nstatus: active\n---\n\nnew\n",
			"---\nid: [unclosed\n---\nbody\n", nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			root := t.TempDir()
			engine := NewVaultEngine(root)
			existing := filepath.Join(root, "04_Knowledge", "concepts", "same-name.md")
			write(t, existing, original)
			write(t, filepath.Join(root, "04_Knowledge", "rules", "other.md"),
				"---\nid: KNOW-taken\nkind: knowledge\ntitle: Taken\nstatus: active\n---\n\nbody\n")
			if c.extra != "" {
				write(t, filepath.Join(root, "04_Knowledge", "rules", "broken.md"), c.extra)
			}
			draft := filepath.Join(root, "_inbox", "agent", c.file)
			write(t, draft, c.content)
			_, err := engine.PublishKnowledge(draft, "rule", "agent-distiller")
			if err == nil || (c.want != nil && !errors.Is(err, c.want)) {
				t.Fatalf("expected refusal (%v), got %v", c.want, err)
			}
			if data, _ := os.ReadFile(existing); string(data) != original {
				t.Fatalf("existing note changed: %q", data)
			}
			if _, err := os.Stat(filepath.Join(root, "04_Knowledge", "concepts", "unique-name.md")); !os.IsNotExist(err) {
				t.Fatalf("refused draft was written: %v", err)
			}
			if _, err := os.Stat(filepath.Join(root, "_meta", "events")); !os.IsNotExist(err) {
				t.Fatalf("a refused publish wrote an event: %v", err)
			}
		})
	}
}

func TestFindRecordPathKnowledgeRequiresExactFrontmatterID(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)
	dir := filepath.Join(root, "04_Knowledge", "concepts")
	if err := os.MkdirAll(dir, 0755); err != nil {
		t.Fatal(err)
	}
	longer := filepath.Join(dir, "KNOW-foo-bar.md")
	exact := filepath.Join(dir, "KNOW-foo.md")
	if err := os.WriteFile(longer, []byte("---\nschema: knowledge/v1\nid: KNOW-foo-bar\nkind: knowledge\ntitle: Longer\nstatus: active\n---\n\nbody\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(exact, []byte("---\nschema: knowledge/v1\nid: KNOW-foo\nkind: knowledge\ntitle: Exact\nstatus: active\n---\n\nbody\n"), 0644); err != nil {
		t.Fatal(err)
	}
	got, err := engine.FindRecordPath("KNOW-foo")
	if err != nil {
		t.Fatalf("FindRecordPath(KNOW-foo) failed: %v", err)
	}
	if got != exact {
		t.Fatalf("FindRecordPath(KNOW-foo) = %s, want %s", got, exact)
	}
	if _, err := engine.FindRecordPath("KNOW-fo"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("FindRecordPath(KNOW-fo) = %v, want ErrNotFound", err)
	}
}

func TestArchiveKnowledgeMovesAutoDistilledProbationAndRefusesOthers(t *testing.T) {
	root := setupTestVault(t)
	engine := NewVaultEngine(root)
	dir := filepath.Join(root, "04_Knowledge", "concepts")
	if err := os.MkdirAll(dir, 0755); err != nil {
		t.Fatal(err)
	}
	writeNote := func(name, id, tags string) string {
		p := filepath.Join(dir, name)
		content := fmt.Sprintf("---\nschema: knowledge/v1\nid: %s\nkind: knowledge\ntitle: %s\nstatus: active\ntags: %s\n---\n\nLesson body.\n", id, id, tags)
		if err := os.WriteFile(p, []byte(content), 0644); err != nil {
			t.Fatal(err)
		}
		return p
	}
	both := writeNote("auto.md", "KNOW-auto", "[auto-distilled, probation]")
	onlyProb := writeNote("human.md", "KNOW-human", "[probation]")
	onlyAuto := writeNote("graduated.md", "KNOW-graduated", "[auto-distilled]")
	existing := writeNote("dup.md", "KNOW-dup", "[auto-distilled, probation]")
	if err := os.MkdirAll(filepath.Join(root, "_archive", "knowledges"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "_archive", "knowledges", "dup.md"), []byte("taken\n"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := engine.RebuildIndexes(); err != nil {
		t.Fatal(err)
	}

	relDest, err := engine.ArchiveKnowledge("KNOW-auto", "agent-distiller")
	if err != nil {
		t.Fatalf("ArchiveKnowledge(KNOW-auto) failed: %v", err)
	}
	if relDest != "_archive/knowledges/auto.md" {
		t.Fatalf("relDest = %q, want _archive/knowledges/auto.md", relDest)
	}
	if _, err := os.Stat(both); !os.IsNotExist(err) {
		t.Fatalf("source note still exists after archive")
	}
	archivedBytes, err := os.ReadFile(filepath.Join(root, relDest))
	if err != nil {
		t.Fatalf("archived note missing: %v", err)
	}
	fm, _, err := engine.ParseMarkdown(string(archivedBytes))
	if err != nil {
		t.Fatal(err)
	}
	if fm["status"] != "archived" || fm["archived_at"] == "" || fm["archived_at"] == nil {
		t.Fatalf("unexpected archived frontmatter: %+v", fm)
	}
	idxData, _ := os.ReadFile(filepath.Join(root, "_meta", "indexes", "knowledge.jsonl"))
	if strings.Contains(string(idxData), "KNOW-auto") {
		t.Fatalf("archived note still present in knowledge.jsonl")
	}

	for _, tc := range []struct {
		id   string
		path string
		want error
	}{
		{"KNOW-human", onlyProb, ErrValidation},
		{"KNOW-graduated", onlyAuto, ErrValidation},
		{"KNOW-dup", existing, ErrExists},
	} {
		if _, err := engine.ArchiveKnowledge(tc.id, "agent-distiller"); !errors.Is(err, tc.want) {
			t.Fatalf("ArchiveKnowledge(%s) err = %v, want %v", tc.id, err, tc.want)
		}
		if _, err := os.Stat(tc.path); err != nil {
			t.Fatalf("refused note %s was moved or deleted: %v", tc.id, err)
		}
	}
}
