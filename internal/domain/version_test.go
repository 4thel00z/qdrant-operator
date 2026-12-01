package domain_test

import (
	"strings"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
)

func TestVersionStepAllowsAdjacentMinorVersionsOnly(t *testing.T) {
	cases := []struct {
		from    string
		to      string
		allowed bool
	}{
		{"", "v1.20.2", true},
		{"v1.16.3", "v1.16.3", true},
		{"v1.16.3", "1.16.4", true},
		{"v1.16.3", "v1.17.0", true},
		{"v1.17.0", "v1.16.3", true},
		{"v1.16.3", "v1.18.0", false},
		{"v1.16.3", "v1.20.2", false},
		{"v1.20.2", "v1.18.0", false},
		{"v1.16.3", "v2.0.0", false},
		{"v1.16.3", "latest", true},
		{"dev", "v1.20.2", true},
	}
	for _, c := range cases {
		err := domain.VersionStep(c.from, c.to)
		if (err == nil) != c.allowed {
			t.Errorf("%q to %q: allowed %v, got %v", c.from, c.to, c.allowed, err)
		}
	}
}

func TestParseQdrantVersionAcceptsAnOptionalPrefix(t *testing.T) {
	for _, text := range []string{"v1.20.2", "1.20.2"} {
		version, ok := domain.ParseQdrantVersion(text)
		if !ok || version != (domain.QdrantVersion{Major: 1, Minor: 20, Patch: 2}) {
			t.Errorf("%s: %+v %v", text, version, ok)
		}
	}
	for _, text := range []string{"1.20", "1.20.2-rc1", "v1.x.0", ""} {
		if _, ok := domain.ParseQdrantVersion(text); ok {
			t.Errorf("%q parsed", text)
		}
	}
}

func TestHeldVersionNamesTheAnnotationAndHonoursIt(t *testing.T) {
	spec := domain.DefaultClusterSpec("db", "search", "v1.20.2")
	err := spec.HeldVersion("v1.18.0")
	if err == nil || !strings.Contains(err.Error(), domain.AllowVersionSkipAnnotation+"=true") {
		t.Fatalf("held %v", err)
	}
	if err := spec.HeldVersion("v1.19.1"); err != nil {
		t.Errorf("adjacent step held: %v", err)
	}
	spec.AllowVersionSkip = true
	if err := spec.HeldVersion("v1.18.0"); err != nil {
		t.Errorf("allowed skip held: %v", err)
	}
}
