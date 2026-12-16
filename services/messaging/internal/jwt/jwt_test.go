// Copyright 2026 The Nexus Authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package jwt_test

import (
	"encoding/json"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/thequantaspace/nexus/services/messaging/internal/jwt"
)

type vectors struct {
	Secret        string
	Tenant        string
	Now           int64
	LeewaySeconds int64
	Sign, Valid   []struct {
		Name, Token string
		Claims      jwt.Claims
	}
	Invalid []struct{ Name, Token string }
}

// TestSharedVectors runs tests/jwt/vectors.json, which every Nexus service passes.
func TestSharedVectors(t *testing.T) {
	raw, err := os.ReadFile("../../../../tests/jwt/vectors.json")
	if err != nil {
		t.Fatal(err)
	}
	var v vectors
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatal(err)
	}
	if time.Duration(v.LeewaySeconds)*time.Second != jwt.Leeway {
		t.Fatalf("leeway %ds, want %s", v.LeewaySeconds, jwt.Leeway)
	}
	now := time.Unix(v.Now, 0)
	ver := jwt.NewVerifier(v.Secret, v.Tenant)
	for _, s := range v.Sign {
		if got := jwt.Sign([]byte(v.Secret), s.Claims); got != s.Token {
			t.Errorf("sign %s: got a different token", s.Name)
		}
	}
	for _, c := range append(v.Sign, v.Valid...) {
		if got, err := ver.Verify(c.Token, now); err != nil || got != c.Claims {
			t.Errorf("valid %s: %+v %v", c.Name, got, err)
		}
	}
	for _, c := range v.Invalid {
		if _, err := ver.Verify(c.Token, now); err == nil {
			t.Errorf("invalid %s was accepted", c.Name)
		}
	}
	t.Logf("jwt vectors: %d sign, %d valid, %d invalid passed", len(v.Sign), len(v.Valid), len(v.Invalid))
}

func TestReasons(t *testing.T) {
	secret := []byte("s")
	c := jwt.Claims{Iss: jwt.Issuer, Aud: jwt.Audience, Sub: "u", Tenant: "t1", Role: "member", Iat: 100, Exp: 200}
	ver := jwt.NewVerifier("s", "t1")
	for name, tc := range map[string]struct {
		token string
		now   int64
		want  error
	}{
		"ok at the leeway edge": {jwt.Sign(secret, c), 230, nil},
		"expired":               {jwt.Sign(secret, c), 231, jwt.ErrExpired},
		"other key":             {jwt.Sign([]byte("x"), c), 150, jwt.ErrSignature},
		"garbage":               {"a.b", 150, jwt.ErrMalformed},
	} {
		if _, err := ver.Verify(tc.token, time.Unix(tc.now, 0)); !errors.Is(err, tc.want) {
			t.Errorf("%s: %v, want %v", name, err, tc.want)
		}
	}
}
