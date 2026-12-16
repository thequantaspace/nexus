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

// Package messaging queries the messaging service's internal GET /messages/search over mTLS.
package messaging

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"go.opentelemetry.io/otel/propagation"
)

const (
	requestTimeout = 5 * time.Second
	maxReplyBytes  = 4 << 20
)

// Client calls messaging. Errors name the status or failure class only, never the query or token.
type Client struct {
	HTTP *http.Client
	URL  string // such as https://messaging:8443
}

// New returns a Client that presents our certificate and trusts only the platform CA.
func New(baseURL string, tlsCfg *tls.Config) *Client {
	return &Client{URL: baseURL, HTTP: &http.Client{
		Timeout:   requestTimeout,
		Transport: &http.Transport{TLSClientConfig: tlsCfg, ForceAttemptHTTP2: true, MaxIdleConnsPerHost: 8},
	}}
}

// Search returns the messages matching query, newest first, forwarding the caller's token.
func (c *Client) Search(ctx context.Context, query string, limit int, token string) ([]map[string]any, error) {
	u := strings.TrimRight(c.URL, "/") + "/messages/search?" +
		url.Values{"q": {query}, "limit": {strconv.Itoa(limit)}}.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, fmt.Errorf("messaging: bad request")
	}
	req.Header.Set("Authorization", "Bearer "+token)
	propagation.TraceContext{}.Inject(ctx, propagation.HeaderCarrier(req.Header))
	resp, err := c.HTTP.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, fmt.Errorf("messaging: timeout")
		}
		return nil, fmt.Errorf("messaging: unreachable")
	}
	defer func() { _ = resp.Body.Close() }()
	body := io.LimitReader(resp.Body, maxReplyBytes)
	if resp.StatusCode != http.StatusOK {
		_, _ = io.Copy(io.Discard, body)
		return nil, fmt.Errorf("messaging: status %d", resp.StatusCode)
	}
	var out struct {
		Results []map[string]any `json:"results"`
	}
	if err := json.NewDecoder(body).Decode(&out); err != nil {
		return nil, fmt.Errorf("messaging: bad reply")
	}
	if out.Results == nil {
		out.Results = []map[string]any{}
	}
	return out.Results, nil
}
