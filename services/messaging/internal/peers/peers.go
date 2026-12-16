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

// Package peers calls the two services messaging depends on, over mTLS: workspace, to check that a
// channel exists, and realtime-gateway, to fan a new message out to open sockets.
package peers

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"go.opentelemetry.io/otel/propagation"

	"github.com/thequantaspace/nexus/services/messaging/internal/store"
)

const (
	// requestTimeout bounds any one peer call; callers may set a shorter deadline.
	requestTimeout = 5 * time.Second
	maxReplyBytes  = 1 << 20
)

// NewClient returns an HTTP client that presents our certificate and trusts only the platform CA.
func NewClient(tlsCfg *tls.Config) *http.Client {
	return &http.Client{
		Timeout:   requestTimeout,
		Transport: &http.Transport{TLSClientConfig: tlsCfg, ForceAttemptHTTP2: true, MaxIdleConnsPerHost: 8},
	}
}

// Workspace checks channels against the workspace service.
type Workspace struct {
	HTTP *http.Client
	URL  string // such as https://workspace:8443
}

// ChannelExists reports whether the tenant has the channel. It asks workspace for the channel list
// as the caller, forwarding the caller's token, so workspace applies its own rules to the request.
func (w *Workspace) ChannelExists(ctx context.Context, channelID, token string) (bool, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(w.URL, "/")+"/channels", nil)
	if err != nil {
		return false, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	var body struct {
		Channels []struct {
			ID string `json:"id"`
		} `json:"channels"`
	}
	if err := call(w.HTTP, req, http.StatusOK, &body); err != nil {
		return false, fmt.Errorf("workspace: %w", err)
	}
	for _, c := range body.Channels {
		if strings.EqualFold(c.ID, channelID) {
			return true, nil
		}
	}
	return false, nil
}

// Realtime hands new messages to realtime-gateway.
type Realtime struct {
	HTTP *http.Client
	URL  string // such as https://realtime-gateway:8443
}

// Publish sends the message to every open socket of the tenant. Realtime answers 202 once Redis
// has the event.
func (r *Realtime) Publish(ctx context.Context, m store.Message) error {
	payload, err := json.Marshal(map[string]store.Message{"message": m})
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(r.URL, "/")+"/publish", bytes.NewReader(payload))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	if err := call(r.HTTP, req, http.StatusAccepted, nil); err != nil {
		return fmt.Errorf("realtime: %w", err)
	}
	return nil
}

// call sends req with the trace context and decodes a reply with status want into out. Errors name
// the status or the failure class only; they never carry a body, a token or a message.
func call(c *http.Client, req *http.Request, want int, out any) error {
	propagation.TraceContext{}.Inject(req.Context(), propagation.HeaderCarrier(req.Header))
	resp, err := c.Do(req)
	if err != nil {
		if req.Context().Err() != nil {
			return fmt.Errorf("timeout")
		}
		return fmt.Errorf("unreachable")
	}
	defer func() { _ = resp.Body.Close() }()
	body := io.LimitReader(resp.Body, maxReplyBytes)
	if resp.StatusCode != want {
		_, _ = io.Copy(io.Discard, body)
		return fmt.Errorf("status %d", resp.StatusCode)
	}
	if out == nil {
		_, _ = io.Copy(io.Discard, body)
		return nil
	}
	if err := json.NewDecoder(body).Decode(out); err != nil {
		return fmt.Errorf("bad reply")
	}
	return nil
}
