package domain_test

import (
	"reflect"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
)

func strandedSurvey() []domain.CollectionShards {
	return []domain.CollectionShards{
		{Collection: "docs", Replicas: []domain.Replica{
			{ShardID: 0, PeerID: 100, State: domain.ShardActive},
			{ShardID: 1, PeerID: 101, State: domain.ShardActive},
			{ShardID: 2, PeerID: 102, State: domain.ShardActive},
		}},
		{Collection: "notes", Replicas: []domain.Replica{
			{ShardID: 0, PeerID: 100, State: "Dead"},
			{ShardID: 0, PeerID: 101, State: domain.ShardActive},
			{ShardID: 1, PeerID: 100, State: "Partial"},
		}},
	}
}

func TestUnavailableShardsAreThoseWithoutAnActiveReplicaOnARunningPeer(t *testing.T) {
	got := domain.UnavailableShards(strandedSurvey(), []uint64{100, 101})

	want := []domain.ShardLoss{{Collection: "docs", ShardID: 2}, {Collection: "notes", ShardID: 1}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestEveryShardIsAvailableWhenEachHasAnActiveReplicaOnARunningPeer(t *testing.T) {
	survey := strandedSurvey()[:1]

	if got := domain.UnavailableShards(survey, []uint64{100, 101, 102}); len(got) != 0 {
		t.Fatalf("got %v", got)
	}
}
