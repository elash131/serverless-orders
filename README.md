# Serverless Orders

A serverless order management system for small businesses. Final project of an AWS course.

Each user is one business. A business creates, views, updates and deletes its own orders, gets an
email when an order is deleted, downloads a PDF report of deleted orders, and imports orders from a
CSV file.

**Web app:** https://elash131.github.io/serverless-orders/

![Architecture](architecture/architecture.png)

| Path | Contents |
|---|---|
| `backend/` | Code of the seven Lambda functions |
| `emails/` | The verification email that Cognito sends at sign-up |
| `docs/` | The web app (HTML, CSS, JavaScript), hosted on GitHub Pages |
| `architecture/` | The architecture diagram |
| `deploy.py` | Sets up or updates the whole system in an AWS account, main or backup |
| `scripts/check.py` | Tests the whole system on the real account and cleans up after itself |
| `postman/` | API tests for Postman. Enter an email and password of a site user in the Variables tab, then run the folder "Tests" |
| `demo/bakery-orders-120.csv` | 120 sample orders for trying the CSV import |
| `submission/` | The submission document (Word), without ID numbers |
| `presentation/` | The slides, with speaker notes in Hebrew |
| `defense/` | What we did and why, for each section of the assignment (Word, in Hebrew) |

## Deploy

In AWS CloudShell, in us-east-1:

```
git clone https://github.com/elash131/serverless-orders
cd serverless-orders
python3 deploy.py
python3 scripts/check.py
```

`deploy.py` ends by printing the settings for the web app. Copy them to `docs/config.js`, under
`main` or `backup`. The backup site opens with `?env=backup` at the end of the address.

## At the start of each lab session

The delete and import triggers may be off. This command switches them back on:

```
python3 deploy.py --triggers
```

They can take a few minutes to start working.

Photos on the landing page are from Unsplash, by Dan Burton, Elisha Terada, M. Cooper and Dominik Pearce (Unsplash License).
