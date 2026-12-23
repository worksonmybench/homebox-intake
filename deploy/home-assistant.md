# Checkout reminders on a phone, through Home Assistant

Intake only POSTs JSON to a URL when a checkout is due. This turns that into an Android
notification with three buttons: **Put back** (opens the checkout's page), **Later: 1 day**
and **Later: 1 week**. Written for the Home Assistant Companion app; not tied to it.

## What intake sends

`POST INTAKE_NAG_WEBHOOK`, when a checkout is due and every `INTAKE_NAG_REPEAT_HOURS` after:

```json
{"event": "due", "id": 3, "tag": "checkout_3", "title": "Trip bag", "count": 2,
 "boxes": ["B012", "B047"], "items": ["Cable tester", "Controller"],
 "message": "2 things still out: Trip bag (from B012, B047)",
 "due": "2026-06-01T19:00:00+00:00", "url": "https://inv.example.com/out/3"}
```

and, when the last item is back or the due time is moved:

```json
{"event": "clear", "id": 3, "tag": "checkout_3"}
```

A send that fails is tried again half a minute later. To move the due time:
`POST /out/3/later` with form field `hours=24`.

## Home Assistant

1. Pick a long random webhook id (`openssl rand -hex 16`) and set, in intake's `.env`:
   `INTAKE_NAG_WEBHOOK=http://homeassistant.example.test:8123/api/webhook/<that id>`
   and `TZ=` to the local timezone. Redeploy intake.

2. `configuration.yaml` (restart Home Assistant afterwards):

   ```yaml
   rest_command:
     inventory_checkout_later:
       url: "http://inv.example.test/out/{{ id }}/later"
       method: post
       content_type: "application/x-www-form-urlencoded"
       payload: "hours={{ hours }}"
   ```

3. An automation. Replace the webhook id and the `notify.mobile_app_…` action.

   ```yaml
   alias: Inventory checkout reminders
   mode: parallel
   triggers:
     - trigger: webhook
       webhook_id: REPLACE_WITH_THE_RANDOM_ID
       allowed_methods: [POST]
       local_only: true
       id: hook
     - trigger: event
       event_type: mobile_app_notification_action
       id: tap
   actions:
     - choose:
         - conditions: "{{ trigger.id == 'hook' and trigger.json.event == 'due' }}"
           sequence:
             - action: notify.mobile_app_your_phone
               data:
                 title: "Put it back"
                 message: "{{ trigger.json.message }}"
                 data:
                   tag: "{{ trigger.json.tag }}"
                   channel: Maintenance
                   sticky: "true"            # tapping the body opens the page, keeps the buttons
                   clickAction: "{{ trigger.json.url }}"
                   actions:
                     - action: URI
                       title: Put back
                       uri: "{{ trigger.json.url }}"
                     - action: "CHECKOUT_LATER_24_{{ trigger.json.id }}"
                       title: "Later: 1 day"
                     - action: "CHECKOUT_LATER_168_{{ trigger.json.id }}"
                       title: "Later: 1 week"
         - conditions: "{{ trigger.id == 'hook' and trigger.json.event == 'clear' }}"
           sequence:
             - action: notify.mobile_app_your_phone
               data:
                 message: clear_notification
                 data:
                   tag: "{{ trigger.json.tag }}"
         - conditions: >-
             {{ trigger.id == 'tap'
                and trigger.event.data.action.startswith('CHECKOUT_LATER_') }}
           sequence:
             - action: rest_command.inventory_checkout_later
               data:
                 hours: "{{ trigger.event.data.action.split('_')[2] }}"
                 id: "{{ trigger.event.data.action.split('_')[3] }}"
   ```

Change the two "Later" lengths by changing the hours in the action names (`24`, `168`) and
their titles. Android shows at most three buttons.

## Trying it

`curl -X POST -H 'content-type: application/json' -d '{"event":"due","id":0,"tag":"checkout_0","message":"Test","url":"http://inv.example.test/out"}' http://homeassistant.example.test:8123/api/webhook/<id>`
should put the notification on the phone; the same with `"event":"clear"` takes it down.
