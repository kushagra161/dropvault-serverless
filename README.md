# DropVault — Serverless Secure File-Sharing SaaS on AWS


![dropvault](docs/4_dropvault.png)

A multi-tenant file-sharing backend (think a mini WeTransfer/Google Drive) built entirely on serverless AWS: Cognito auth, API Gateway with a JWT authorizer, Lambda, S3 presigned URLs and DynamoDB, all provisioned with Terraform. It costs ~₹0 at idle.

```
 Browser ──login──▶ Cognito User Pool (email verify, password policy, optional TOTP MFA)
    │ JWT
    ▼
 API Gateway HTTP API ──JWT authorizer──▶ Lambda "api" ──▶ DynamoDB (files, shares + TTL)
    │                                           │
    │  presigned PUT/GET (15 min / 5 min)       │
    ▼                                           ▼
 S3 (private, SSE, CORS, lifecycle → IA) ──ObjectCreated──▶ Lambda "on_upload" (verifies type/size → ready)

 Public:  GET /s/{token} ──▶ atomic download-count check ──▶ 302 to a 60-second presigned URL
```

## Features
- **Direct-to-S3 uploads** via presigned URLs: file bytes never pass through Lambda, so there is no payload limit and no extra compute cost.
- **Shareable links** with expiry (1–168 h) and download limits, enforced by an **atomic conditional DynamoDB update**, so even concurrent clicks cannot exceed the limit. Tokens are 128-bit random, and DynamoDB TTL cleans up expired ones.
- **Multi-tenant isolation:** every query is keyed by the Cognito `sub`; other users get 404 (no existence leak).
- **Upload verification:** an S3-triggered Lambda deletes objects whose real type or size differ from what was declared, which blocks quota and type bypass.
- **Per-user storage quota**, a file-type allow-list, and filename sanitisation.
- **Security:** private bucket with Block Public Access, SSE encryption, enforced encryption header on uploads, least-privilege IAM scoped to `users/*`, API throttling, CORS locked to the frontend origin.
- **Cost optimisation:** on-demand DynamoDB, a lifecycle move to S3 Standard-IA after 30 days, and cleanup of aborted multipart uploads.

## API
| Route | Auth | Purpose |
|---|---|---|
| `POST /files` `{name, content_type, size}` | JWT | Returns a presigned upload URL |
| `GET /files` | JWT | Lists my files |
| `GET /files/{id}` | JWT | Returns a 5-minute download URL |
| `DELETE /files/{id}` | JWT | Deletes the file |
| `POST /files/{id}/share` `{expires_hours, max_downloads}` | JWT | Creates a share link |
| `GET /s/{token}` | public | Redirects to the file while the link is valid |

## Run tests (no AWS account needed)
```bash
pip install boto3 "moto[all]" pytest requests
pytest -q   # upload → S3 trigger → share → download limit; tenant isolation; quota; spoofed upload rejected
```

## Deploy
```bash
cd terraform && terraform init && terraform apply
# Create a user in Cognito, sign in (Amplify / AWS CLI initiate-auth), then:
curl -X POST "$API/files" -H "Authorization: $ID_TOKEN" -d '{"name":"cv.pdf","content_type":"application/pdf","size":120000}'
```
Run `terraform destroy` when you are done.
