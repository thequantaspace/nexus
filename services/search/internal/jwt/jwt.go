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

// Package jwt signs and verifies the HS256 tokens Nexus uses (docs/auth.md, "Tokens"), with the
// standard library only. The key is the UTF-8 bytes of JWT_SECRET as given; we never decode it.
// Every Go service carries an identical copy of this package, and every copy passes the shared
// vectors in tests/jwt/vectors.json.
package jwt

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"time"
)

// The fixed claims and the clock skew we allow on exp.
const (
	Issuer   = "nexus-auth"
	Audience = "nexus"
	Leeway   = 30 * time.Second
	header   = `{"alg":"HS256","typ":"JWT"}`
	maxLen   = 4096
)

// Errors name why a token was refused, for the auth_outcome attribute. None carries the token.
var (
	ErrMalformed = errors.New("malformed token")
	ErrAlgorithm = errors.New("algorithm is not HS256")
	ErrSignature = errors.New("bad signature")
	ErrClaims    = errors.New("wrong issuer, audience or tenant")
	ErrExpired   = errors.New("expired token")
)

// Claims are what auth signs. They carry no email or name.
type Claims struct {
	Iss    string `json:"iss"`
	Aud    string `json:"aud"`
	Sub    string `json:"sub"`
	Tenant string `json:"tenant"`
	Role   string `json:"role"`
	Iat    int64  `json:"iat"`
	Exp    int64  `json:"exp"`
}

var b64 = base64.RawURLEncoding.Strict()

// Sign returns the compact token for c, signed with secret.
func Sign(secret []byte, c Claims) string {
	payload, _ := json.Marshal(c) // a struct of strings and integers always marshals
	input := b64.EncodeToString([]byte(header)) + "." + b64.EncodeToString(payload)
	return input + "." + b64.EncodeToString(mac(secret, input))
}

func mac(secret []byte, input string) []byte {
	m := hmac.New(sha256.New, secret)
	m.Write([]byte(input))
	return m.Sum(nil)
}

// Verifier checks tokens for one tenant with one key.
type Verifier struct {
	secret []byte
	tenant string
}

// NewVerifier returns a Verifier for tenant's tokens.
func NewVerifier(secret, tenant string) *Verifier {
	return &Verifier{secret: []byte(secret), tenant: tenant}
}

// Verify checks, in order: the shape, alg exactly HS256, the signature in constant time, then
// iss, aud, tenant and exp (with Leeway) at now.
func (v *Verifier) Verify(token string, now time.Time) (Claims, error) {
	if len(token) > maxLen || strings.Count(token, ".") != 2 {
		return Claims{}, ErrMalformed
	}
	head, rest, _ := strings.Cut(token, ".")
	payload, sigText, _ := strings.Cut(rest, ".")
	var h struct {
		Alg string `json:"alg"`
	}
	if err := decode(head, &h); err != nil {
		return Claims{}, err
	}
	if h.Alg != "HS256" {
		return Claims{}, ErrAlgorithm
	}
	got, err := b64.DecodeString(sigText)
	if err != nil {
		return Claims{}, ErrMalformed
	}
	if !hmac.Equal(got, mac(v.secret, head+"."+payload)) {
		return Claims{}, ErrSignature
	}
	var raw struct {
		Iss    *string `json:"iss"`
		Aud    *string `json:"aud"`
		Sub    *string `json:"sub"`
		Tenant *string `json:"tenant"`
		Role   *string `json:"role"`
		Iat    *int64  `json:"iat"`
		Exp    *int64  `json:"exp"`
	}
	if err := decode(payload, &raw); err != nil {
		return Claims{}, err
	}
	if raw.Iss == nil || raw.Aud == nil || raw.Sub == nil || raw.Tenant == nil || raw.Role == nil || raw.Iat == nil || raw.Exp == nil {
		return Claims{}, ErrMalformed
	}
	c := Claims{Iss: *raw.Iss, Aud: *raw.Aud, Sub: *raw.Sub, Tenant: *raw.Tenant, Role: *raw.Role, Iat: *raw.Iat, Exp: *raw.Exp}
	if c.Iss != Issuer || c.Aud != Audience || c.Tenant != v.tenant {
		return Claims{}, ErrClaims
	}
	if now.Unix() > c.Exp+int64(Leeway/time.Second) {
		return Claims{}, ErrExpired
	}
	return c, nil
}

func decode(segment string, v any) error {
	b, err := b64.DecodeString(segment)
	if err != nil || json.Unmarshal(b, v) != nil {
		return ErrMalformed
	}
	return nil
}
