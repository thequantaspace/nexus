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

package server

// Routes are the messaging endpoints from docs/messaging.md. GET /messages/search is internal: the
// tenant HTTPRoute doesn't route it, and only INTERNAL_CLIENTS may call it.
var Routes = []Route{
	{"POST", "/messages"},
	{"GET", "/channels/{id}/messages"},
	{"GET", "/messages/search"},
}
