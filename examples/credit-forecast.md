# Credit forecast and alerts

The extra entities do not change the numeric **Days left** sensor or query the meter more often.

- **Meter days left status** preserves the meter's text (for example, BELOW 1).
- **Estimated credit remaining** uses the balance at its actual read time and the last seven days' spending. It counts down once a minute, and becomes unavailable if the balance is older than three poll intervals (minimum 30 minutes), the weekly spend is older than 24 hours, or the inputs are invalid.
- **Estimated credit exhaustion** is a timestamp, not a guarantee of disconnection; budget and consumption can change.
- **Credit warning lead time** defaults to 24 hours. Set to 0 to disable the warning, or choose up to 168 hours.
- **Low credit warning** is a binary sensor for custom automations. A Home Assistant persistent notification is created once per warning episode; it is dismissed when a valid forecast recovers or the threshold is disabled. An unavailable reading does not trigger a new warning. The persistent notification is not a mobile push notification.

For mobile push, create a Home Assistant automation triggered when the Low credit warning binary sensor changes to on, and choose your mobile app notification action. Retain existing low-balance warnings as a complementary measure.

These forecasts use recent spend, not a guaranteed supply-disconnection time. Check the physical meter when credit is low.
