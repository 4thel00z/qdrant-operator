package domain

import (
	"fmt"
	"strconv"
	"strings"
)

// AllowVersionSkipAnnotation set to "true" on a QdrantCluster lets a version change skip minor releases.
const AllowVersionSkipAnnotation = "qdrant.io/allow-version-skip"

type QdrantVersion struct {
	Major int
	Minor int
	Patch int
}

// ParseQdrantVersion reads "1.20.2" or "v1.20.2"; anything else is not a release version.
func ParseQdrantVersion(text string) (QdrantVersion, bool) {
	parts := strings.Split(strings.TrimPrefix(text, "v"), ".")
	if len(parts) != 3 {
		return QdrantVersion{}, false
	}
	numbers := make([]int, 0, len(parts))
	for _, part := range parts {
		number, err := strconv.Atoi(part)
		if err != nil || number < 0 {
			return QdrantVersion{}, false
		}
		numbers = append(numbers, number)
	}
	return QdrantVersion{Major: numbers[0], Minor: numbers[1], Patch: numbers[2]}, true
}

func (v QdrantVersion) String() string {
	return fmt.Sprintf("%d.%d.%d", v.Major, v.Minor, v.Patch)
}

// VersionStep explains why moving a running cluster from one Qdrant version to another is unsafe:
// Qdrant supports rolling changes between adjacent minor versions only, in either direction.
// It returns nil for a new cluster, an adjacent step, or a version it cannot parse.
func VersionStep(from string, to string) error {
	current, ok := ParseQdrantVersion(from)
	if !ok {
		return nil
	}
	target, ok := ParseQdrantVersion(to)
	if !ok {
		return nil
	}
	if current.Major != target.Major {
		return fmt.Errorf("version %s to %s crosses a major version; Qdrant supports rolling changes between adjacent minor versions only", current, target)
	}
	if target.Minor > current.Minor+1 {
		return fmt.Errorf("upgrade from %s to %s skips minor versions; upgrade one minor version at a time (next: %d.%d)", current, target, current.Major, current.Minor+1)
	}
	if target.Minor < current.Minor-1 {
		return fmt.Errorf("downgrade from %s to %s skips minor versions; Qdrant supports rolling changes between adjacent minor versions only", current, target)
	}
	return nil
}

// HeldVersion explains why the operator holds back this spec's version on a cluster running applied;
// nil when the change may go ahead.
func (c ClusterSpec) HeldVersion(applied string) error {
	if c.AllowVersionSkip {
		return nil
	}
	if err := VersionStep(applied, c.Version); err != nil {
		return fmt.Errorf("%w, or set the annotation %s=true", err, AllowVersionSkipAnnotation)
	}
	return nil
}
