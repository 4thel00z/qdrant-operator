package usecases_test

import (
	"context"
	"testing"

	"github.com/4thel00z/qdrant-operator/internal/domain"
	"github.com/4thel00z/qdrant-operator/internal/usecases"
)

func TestSurveyTakesReplicationFactorsFromTheNodeAndDefaultsToOne(t *testing.T) {
	qdrant := peeredQdrant(3)
	qdrant.Factors["docs"] = 2
	qdrant.AddCollection(clusterPodURL(0), "notes", 0, nil)

	survey, err := usecases.SurveyCollections(context.Background(), qdrant, domain.QdrantNode{URL: clusterPodURL(0)})
	if err != nil {
		t.Fatal(err)
	}

	factors := map[string]int{}
	for _, collection := range survey {
		factors[collection.Collection] = collection.ReplicationFactor
	}
	if factors["docs"] != 2 || factors["notes"] != 1 || len(factors) != 2 {
		t.Fatalf("factors %v", factors)
	}
}
