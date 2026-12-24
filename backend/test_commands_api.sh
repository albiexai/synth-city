#!/bin/bash
# Test script for Commands API endpoints

# Usage: bash backend/test_commands_api.sh [--operator-token-file FILE]
# With sign-in on, the file (mode 600) holds the operator key.
source "$(dirname -- "${BASH_SOURCE[0]}")/../scripts/operator-token.sh"
take_operator_token_file "$@" || exit 1

BASE_URL="${BASE_URL:-http://localhost:8000/api/v1}"
if [[ -n $operator_token_file ]]; then
  read_operator_token "$operator_token_file" "$BASE_URL" || exit 1
fi
require_operator_token_when_signin_is_on "${BASE_URL%/api/v1}" || exit 1

echo "======================================"
echo "Testing Commands API Endpoints"
echo "======================================"
echo ""

# Test 1: List all commands
echo "1. Testing GET /api/v1/commands"
operator_curl -s "$BASE_URL/commands" | python3 -m json.tool
echo ""
echo ""

# Test 2: Get specific command
echo "2. Testing GET /api/v1/commands/user/plan-project.md"
operator_curl -s "$BASE_URL/commands/user/plan-project.md" | python3 -m json.tool
echo ""
echo ""

# Test 3: Create a new command
echo "3. Testing POST /api/v1/commands (create test-command)"
operator_curl -s -X POST "$BASE_URL/commands" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "test-command",
    "scope": "project",
    "description": "A test command for API verification",
    "allowed_tools": ["Read", "Write"],
    "content": "This is a test command.\n\nUsage: /test-command"
  }' | python3 -m json.tool
echo ""
echo ""

# Test 4: List commands again to see the new command
echo "4. Testing GET /api/v1/commands (should now include test-command)"
operator_curl -s "$BASE_URL/commands" | python3 -m json.tool
echo ""
echo ""

# Test 5: Update the command
echo "5. Testing PUT /api/v1/commands/project/test-command.md"
operator_curl -s -X PUT "$BASE_URL/commands/project/test-command.md" \
  -H "Content-Type: application/json" \
  -d '{
    "description": "Updated test command description",
    "content": "This is an UPDATED test command.\n\nUsage: /test-command <args>"
  }' | python3 -m json.tool
echo ""
echo ""

# Test 6: Delete the command
echo "6. Testing DELETE /api/v1/commands/project/test-command.md"
operator_curl -s -X DELETE "$BASE_URL/commands/project/test-command.md" -w "\nHTTP Status: %{http_code}\n"
echo ""
echo ""

# Test 7: Verify deletion
echo "7. Testing GET /api/v1/commands (test-command should be gone)"
operator_curl -s "$BASE_URL/commands" | python3 -m json.tool
echo ""
echo ""

echo "======================================"
echo "All tests completed!"
echo "======================================"
