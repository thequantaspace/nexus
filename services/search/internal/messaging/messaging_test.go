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

package messaging

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestSearchCallsMessaging(t *testing.T) {
	var gotQuery, gotLimit, gotAuth, gotPath string
	status, reply := http.StatusOK, `{"results":[{"id":"m1","text":"launch plan"}]}`
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath, gotAuth = r.URL.Path, r.Header.Get("Authorization")
		gotQuery, gotLimit = r.URL.Query().Get("q"), r.URL.Query().Get("limit")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(reply))
	}))
	defer ts.Close()
	c := &Client{HTTP: ts.Client(), URL: ts.URL + "/"}
	ctx := context.Background()

	got, err := c.Search(ctx, "launch & plan", 7, "tok")
	if err != nil || len(got) != 1 || got[0]["text"] != "launch plan" {
		t.Fatalf("results %v %v", got, err)
	}
	if gotPath != "/messages/search" || gotQuery != "launch & plan" || gotLimit != "7" || gotAuth != "Bearer tok" {
		t.Fatalf("request %s q=%q limit=%s auth=%q", gotPath, gotQuery, gotLimit, gotAuth)
	}
	reply = `{"results":null}`
	if got, err := c.Search(ctx, "x", 1, "tok"); err != nil || got == nil || len(got) != 0 {
		t.Fatalf("empty: %#v %v", got, err)
	}
	status = http.StatusForbidden
	_, err = c.Search(ctx, "secretquery", 1, "tok")
	if err == nil || err.Error() != "messaging: status 403" || strings.Contains(err.Error(), "secretquery") {
		t.Fatalf("refused: %v", err)
	}
	status, reply = http.StatusOK, "not json"
	if _, err := c.Search(ctx, "x", 1, "tok"); err == nil || err.Error() != "messaging: bad reply" {
		t.Fatalf("bad reply: %v", err)
	}
}
