// Package jwt signs Qdrant RBAC tokens (HS256, the algorithm Qdrant's parser accepts).
package jwt

import (
	"errors"
	"fmt"

	golangjwt "github.com/golang-jwt/jwt/v5"

	"github.com/4thel00z/qdrant-operator/internal/domain"
)

type Adapter struct{}

func (Adapter) Sign(claims domain.JSON, secret string) (string, error) {
	if secret == "" {
		return "", errors.New("sign HS256 token: signing secret is empty")
	}
	token, err := golangjwt.NewWithClaims(golangjwt.SigningMethodHS256, golangjwt.MapClaims(claims)).SignedString([]byte(secret))
	if err != nil {
		return "", fmt.Errorf("sign HS256 token: %w", err)
	}
	return token, nil
}
