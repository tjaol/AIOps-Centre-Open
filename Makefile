.PHONY: up start down logs test reset ps openapi bench lock

up:      ## build and start everything
	./scripts/start.sh
start: up
bench:   ## speed check of the running platform (Mock only)
	./scripts/bench.sh
down:    ## stop (data is kept; never add -v, see docs/operations.md 数据安全)
	docker compose down
logs:
	docker compose logs -f --tail=100
ps:
	docker compose ps
test:    ## backend tests (in docker) + frontend tests
	docker compose up -d db
	./scripts/test.sh
reset:   ## DANGER: delete the database, all workspaces and agent logins (asks you to type DELETE)
	./scripts/volumes.sh delete
openapi: ## regenerate docs/openapi.json and the frontend API types after changing the API
	cd backend && python -m app.tools.export_openapi
	cd frontend && npm run gen:api
lock:    ## regenerate backend/requirements.lock after changing backend/pyproject.toml (needs uv)
	cd backend && uv pip compile pyproject.toml --extra dev --universal --python-version 3.12 --generate-hashes -o requirements.lock
