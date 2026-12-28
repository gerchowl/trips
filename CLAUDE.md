# trips — public generic layer

This repo is PUBLIC. It holds only mechanics and knowledge that holds anywhere:
the workflow skill, schemas, templates, generic packing lists, and notes on
platforms usable in any destination (Airbnb, Booking, Interhome).

Never commit here: names, emails, phone numbers, addresses of people; real trip
dates; prices actually paid; regional/local agencies (they live in the private
instance repo under `sources/`). `.githooks/pre-commit` runs
`scripts/check-no-pii.sh`; do not bypass it.

Boundary rule: works anywhere AND contains no personal data → here.
Regional, local or personal → the instance repo.

Design and open questions: issue #1.
