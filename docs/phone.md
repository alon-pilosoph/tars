# Calling TARS

TARS can have a phone number. A call is one conversation, awake until someone hangs up, with the same brain, memory and
voice as at home. It can be talked over, and remembers only what was heard of what it was saying.

## How it works

```text
phone → Twilio → tunnel → phone.py → (body link) → calls.py in the voice process
```

- [`phone.py`](../src/voice_assistant/phone.py) is a small web server on the brain's machine: it checks who's calling
  and carries the audio. It has no models and makes no decisions about the conversation.
- [`calls.py`](../src/voice_assistant/calls.py) holds the conversation. It needs `[stt] provider = "flux"`: Flux hears
  the whole call on one stream, and says when the caller starts, may be done, carries on and is done.

**Taking turns.** A reply is started when the caller may be done, and played once they are. What it would do in the
house waits until then.

**Being talked over.** Flux reports a turn once it has heard words, so a cough doesn't count. Neither do "mm-hm" and
"okay" while TARS talks (unless it just asked something), nor its own words coming back from a car's speakers. Anything
else pauses it at once. Two words, or one Flux is sure of, and the rest is dropped; if nothing comes of it (a word from
the radio), TARS goes on from the word it was on. The phone says how far it has played every 0.4 s and the voice says
when each word ends, so the conversation keeps the words that were heard. What the reply set or sent is kept if any of
it was heard.

**Something slow.** "One moment" after 2.5 s without a sound. Talk over a search and it goes on by itself, unless you
call it off ("never mind", "wait", "no"): a second brain with the same conversation takes what you say, and what the
first found is said at the next quiet moment, or sent to the TARS page (and the chat) if you've hung up.

**The voice** goes on from one sentence into the next in one breath with Cartesia; with another voice, or if that
fails, a sentence at a time.

**How it went** is in the voice process's log after each call: the typical and slow-end time to the first sound, and
how many answers were interrupted, resumed, ignored, started early, or finished later.

**Ending.** "Bye" or "hang up", two quiet minutes, or half an hour. The star key stops TARS talking.

## Who may call

1. Twilio's signature on every request, and only numbers in `TARS_PHONE_ALLOWED` and `TARS_PHONE_OTHERS`. A caller's
   number can be faked, so:
2. a PIN of at least 4 digits, said aloud or keyed (keys need no `#`), so it works from a car. The call's audio
   comes to `phone.py` at once, and TARS's voice asks for the PIN on it; Flux hears it there, digit by digit or as a
   time is said ("eleven oh four" is 1104), in a turn or two, and TARS joins the call only once it's right, about a
   second after it's said. Nothing said before then reaches TARS. A turn with no digits (the asking, back from a
   car's speakers) is nothing; more digits than the PIN has, or none in 10 s, are asked again (a tone, without
   TARS's voice) and aren't counted; a wrong one is. Three asks a call. Without a Deepgram key, it's keyed only.
   Each wrong PIN is told in the caller's Telegram chat (`TARS_PHONE_PERSON`'s), and five in a row lock every call
   out until they tap Approve on "Unlock them?" there: a short PIN gets five guesses, not five an hour. The lock and
   the count are kept in `voice_data/phone/lock.json`, through restarts; with no chat, deleting it unlocks.
   The asking is made in TARS's voice when `voice-assistant-phone` starts, once for each voice (kept in
   `voice_data/phone/`); without it, Twilio's voice asks.
3. The audio needs a token from an allowed caller's call: good once, for 30 s, for that call.

A call enters as [the Talk page](bodies.md#the-web-page) does, by a one-time ticket. It's never at home: nothing said on
one unlocks a door, and reminders aren't said on it. Calls aren't
recorded: their words are kept in the conversations, not their audio. The audio passes through Twilio and Deepgram.

### What waits for a tap

A call's caller is known by a PIN, so it does less than a voice at home. What a call may do straight away is listed
([`approvals.py`](../src/voice_assistant/approvals.py)): work the house's devices, feeds, look things up, send
things to the TARS page, put them through to someone, the caller's own timers and reminders, remember something, read about TARS. Anything else
(TARS's settings and wishes, automations, changes through Home Assistant, forgetting something, a message or reminder
for someone else, any new tool) is posted to the caller's Telegram chat with Approve and Cancel, shown whole, and done
when they tap, for 10 minutes, on the call or after it. With no chat, it's refused. The browser's own approval before
an order is the same as ever.

### More than one person

`TARS_PHONE_OTHERS` ("Sam=+15550122, Kim=+15550133", each by their sign-in name) lets others call TARS and be called by
it. The PIN is the same for everyone; the number says who it is, so a call from Sam's phone is Sam's, whoever holds it.
Wrong PINs, from any number, are told to `TARS_PHONE_PERSON`, who alone can unlock calls.

## TARS calling you

"Call me at seven to wake me up", "call me when the washing's done", or "call me" in a chat: TARS rings the PIN
holder's phone. A call is a reminder said on the phone rather than aloud or in a chat (`channel` in
[the reminders' table](reminders.md#design)), so it's listed, put off and cancelled like any other.
[`ringing.py`](../src/voice_assistant/ringing.py), in the same service, makes the call when it's due.

- **Picking up:** TARS says who it is and why it's calling ("Hi Robin, it's TARS. It's time to wake
  up.", or that they asked it to call), once more if nothing comes back. "Got it" (or `#`) ends
  the call; the PIN, said or keyed, lets them talk, as on a call of theirs. Hanging up after hearing it counts as got it.
- **Not reached** (no answer, busy, a voicemail, or somebody who said neither): it's called once more two minutes
  later, then what it was for goes to their Telegram chat, or, with no chat, is said aloud at home.
- **Someone else:** "call Sam and say I'm running late" rings Sam, with "Robin asked me to tell you: They're running
  late." Robin is told how it went, in their Telegram chat or, without one, aloud at home: Sam got it, or wasn't reached
  and where it went instead.
- **Limits:** only `TARS_PHONE_PERSON`, on the first number in `TARS_PHONE_ALLOWED`, and `TARS_PHONE_OTHERS`; one call
  at a time, none while a call is going on, 20 in 24 hours, and none for something due over 15 minutes ago. What a call
  can't do goes to the chat.
- **Whoever picks up hears why it's calling**, before any PIN, so it's not the place for a secret. A voicemail may
  record it. A voicemail that cuts the call off itself after the whole line was said is taken for someone hanging up.

Anyone who can set a reminder can have TARS call that person: someone at home, or in another chat. On a phone call,
having someone else called [waits for a tap](#what-waits-for-a-tap).

To turn it on, add to `.env`: `TWILIO_ACCOUNT_SID`, `TARS_PHONE_NUMBER` (TARS's own, with `+` and the country code) and, if
the number is in a Twilio region other than the US, that region's API host, as `TWILIO_API_HOST`
(`api.dublin.ie1.twilio.com` for Ireland; `TWILIO_AUTH_TOKEN` must be that region's too). The country called has to be allowed in
the Twilio console's voice geographic permissions. Then restart `voice-assistant`, `voice-assistant-telegram` and
`voice-assistant-phone`. Without them TARS isn't told it can call, and never offers to.

## Putting two people through

"Connect me to Sam", or "call Sam", from home, a chat or a call with TARS: TARS rings both and joins the calls
([`connecting.py`](../src/voice_assistant/connecting.py)). It needs two people TARS can call.

1. At home or in a chat, whoever asked is rung first: "Hi Robin, it's TARS. Say okay, and I'll get Sam on the line."
   They wait with a ringing tone. On a call with TARS already, they stay on it, and can go on talking to TARS.
2. The other one is rung: "Hi Sam, it's TARS. I have Robin for you. Say okay, and I'll put them through." Okay, yes, or
   any key; anything else, a voicemail included, is no. If whoever asked hangs up, the ringing stops.
3. Twilio joins the two calls (a conference of two), and TARS is on neither: what they say doesn't come here. It ends
   when either hangs up, or after four hours.

Not reached, whoever asked is told so, and can leave a message: on a call with TARS by just saying it, otherwise once
they've given the PIN.

The one asked for sees TARS's number. Both calls are Twilio's to charge, for as long as they last, and both count
towards the 20 a day. Someone who had TARS call them with a reminder, and is put through on that call, has the half
hour that call may last.

### On the speaker

"Call Sam", said to TARS's own microphone at home, is held right there, hands-free
([`speakercall.py`](../src/voice_assistant/speakercall.py)): the room hears Sam's phone ring, Sam hears "I have Robin
for you, on the speaker" and says okay, and they talk. "Connect me to Sam" or "on my phone" rings Robin's phone instead,
and so does asking in another room, whose body can't hold a call.

- **Hanging up:** Sam hangs up, or "hey TARS", or the stop button. A chime says it's over.
- **The audio** goes from the voice process to `phone.py`, on the same machine, and through Twilio. TARS listens only
  for its name in it, on this machine, and keeps no audio of it. The mute button mutes the call too.
- **The speakerphone** has to take its own sound out of what it hears, as a conference one does. With another, Sam
  hears themselves back.
- **Meanwhile** this room's TARS does nothing else: a timer or a reminder due here is said once the call is over.

## Setting it up

1. A Twilio number with voice, and a tunnel from a public `https://` name to `http://127.0.0.1:8790` on the brain's
   machine, with no sign-in page in front of it.
2. `[bodies] enabled = true`, and in `.env`: `TWILIO_AUTH_TOKEN`, `TARS_PHONE_URL`, `TARS_PHONE_ALLOWED` (`+` and the
   country code), `TARS_PHONE_PIN`, and `TARS_PHONE_PERSON` (their sign-in name).
3. The number's "a call comes in" webhook: `<TARS_PHONE_URL>/voice`, by POST.
4. `deploy/install-pi.sh` sets up `voice-assistant-phone`, which starts at boot. Check: `curl -X POST <TARS_PHONE_URL>/voice` is rejected.
