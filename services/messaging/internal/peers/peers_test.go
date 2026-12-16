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

package peers

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/thequantaspace/nexus/services/messaging/internal/store"
)

const chID = "0b9f6c1e-3d2a-4f5b-8c7d-1e2f3a4b5c6d"

func TestWorkspaceChannelExists(t *testing.T) {
	var gotAuth, gotPath string
	status := http.StatusOK
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth, gotPath = r.Header.Get("Authorization"), r.Method+" "+r.URL.Path
		w.WriteHeader(status)
		_, _ = w.Write([]byte(`{"channels":[{"id":"` + strings.ToUpper(chID) + `","name":"general"}]}`))
	}))
	defer ts.Close()
	ws := &Workspace{HTTP: ts.Client(), URL: ts.URL + "/"}
	ctx := context.Background()

	if ok, err := ws.ChannelExists(ctx, chID, "tok"); !ok || err != nil {
		t.Fatalf("known channel: %v %v", ok, err)
	}
	if gotAuth != "Bearer tok" || gotPath != "GET /channels" {
		t.Fatalf("request %q %q", gotPath, gotAuth)
	}
	if ok, err := ws.ChannelExists(ctx, "11111111-2222-4333-8444-555555555555", "tok"); ok || err != nil {
		t.Fatalf("unknown channel: %v %v", ok, err)
	}
	status = http.StatusUnauthorized
	if _, err := ws.ChannelExists(ctx, chID, "tok"); err == nil || err.Error() != "workspace: status 401" {
		t.Fatalf("refused: %v", err)
	}
}

func TestRealtimePublish(t *testing.T) {
	var got map[string]store.Message
	status := http.StatusAccepted
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/publish" || r.Header.Get("Content-Type") != "application/json" {
			t.Errorf("request %s %s", r.Method, r.URL.Path)
		}
		_ = json.NewDecoder(r.Body).Decode(&got)
		w.WriteHeader(status)
		_, _ = w.Write([]byte(`{"status":"queued"}`))
	}))
	defer ts.Close()
	rt := &Realtime{HTTP: ts.Client(), URL: ts.URL}
	m := store.Message{ID: "id-1", ChannelID: chID, AuthorID: "a", Text: "secret words", CreatedAt: time.Unix(0, 0).UTC()}

	if err := rt.Publish(context.Background(), m); err != nil {
		t.Fatal(err)
	}
	if got["message"] != m {
		t.Fatalf("published %+v", got)
	}
	status = http.StatusServiceUnavailable
	err := rt.Publish(context.Background(), m)
	if err == nil || strings.Contains(err.Error(), "secret") || err.Error() != "realtime: status 503" {
		t.Fatalf("failure: %v", err)
	}
}

func TestPublishHonoursTheDeadline(t *testing.T) {
	block := make(chan struct{})
	ts := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { <-block }))
	defer ts.Close()
	defer close(block)
	rt := &Realtime{HTTP: ts.Client(), URL: ts.URL}
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if err := rt.Publish(ctx, store.Message{}); err == nil || err.Error() != "realtime: timeout" {
		t.Fatalf("err = %v", err)
	}
}
