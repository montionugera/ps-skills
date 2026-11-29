package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"obsidian-vault-engine/pkg/vaultsync"
)

func TestMain(m *testing.M) {
	if os.Getenv("VAULT_ENGINE_RUN_MAIN") == "1" {
		os.Args = append([]string{"vault-engine"}, strings.Split(os.Getenv("VAULT_ENGINE_ARGS"), "\x1f")...)
		main()
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func TestPublishKnowledgeCLIExitsExistsOnlyForAnExistingNote(t *testing.T) {
	root := t.TempDir()
	draft := filepath.Join(root, "_inbox", "agent", "lesson.md")
	if err := os.MkdirAll(filepath.Dir(draft), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(draft, []byte("---\nid: KNOW-lesson\nkind: knowledge\ntitle: Lesson\nstatus: active\n---\n\nbody\n"), 0644); err != nil {
		t.Fatal(err)
	}
	run := func(args ...string) (int, string, string) {
		cmd := exec.Command(os.Args[0], "-test.run=^$")
		cmd.Env = append(os.Environ(), "VAULT_ENGINE_RUN_MAIN=1", "VAULT_ROOT="+root,
			"VAULT_ENGINE_ARGS="+strings.Join(args, "\x1f"))
		var stdout, stderr strings.Builder
		cmd.Stdout, cmd.Stderr = &stdout, &stderr
		err := cmd.Run()
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			return exit.ExitCode(), stdout.String(), stderr.String()
		}
		if err != nil {
			t.Fatal(err)
		}
		return 0, stdout.String(), stderr.String()
	}
	t.Run("first publish", func(t *testing.T) {
		code, out, errOut := run("publish-knowledge", draft, "rule", "agent-distiller")
		if code != 0 || !strings.Contains(out, "Published knowledge note as KNOW-lesson") {
			t.Fatalf("exit %d stdout %q stderr %q", code, out, errOut)
		}
	})
	t.Run("same note again", func(t *testing.T) {
		code, _, errOut := run("publish-knowledge", draft, "rule", "agent-distiller")
		if code != vaultsync.ExitExists || !strings.Contains(errOut, "already exists") {
			t.Fatalf("exit %d stderr %q", code, errOut)
		}
	})
	t.Run("other failure", func(t *testing.T) {
		code, _, _ := run("publish-knowledge", filepath.Join(root, "missing.md"), "rule", "agent-distiller")
		if code != vaultsync.ExitEngineError {
			t.Fatalf("exit %d", code)
		}
	})
}
