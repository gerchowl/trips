---
slug: booking
name: Booking.com
kind: platform
coverage: ["*"]
url: https://www.booking.com
booking: online-booking
automation: never        # guest-side API is partner-only
---

- Check whether the rate is non-refundable vs. flexible; record `freeCancelBy`.
- Taxes/cleaning sometimes payable on site — record in `includes`.
