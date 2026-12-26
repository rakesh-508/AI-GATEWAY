# Step 21 (bonus): Hindi PII

## Goal
Indian users don't only type `9876543210`. They type in Hindi, in Hinglish, and through voice-to-text,
which writes numbers as **words**. All of these must be hidden before a provider or a log sees them:

| What the user typed | What the provider sees |
|---|---|
| मेरा नंबर नौ आठ सात छह पांच चार तीन दो एक शून्य है | मेरा नंबर [PHONE_1] है |
| mera number nau aath saat chhe paanch chaar teen do ek shunya hai | mera number [PHONE_1] hai |
| call nine double eight seven six five four three two one | call [PHONE_1] |
| 98765 four three two one zero | [PHONE_1] |
| aadhaar saat do chhe shunya ek aath ek paanch nau shunya aath do | aadhaar [AADHAAR_1] |
| ravi एट gmail डॉट com / ravi at the rate gmail dot com | [EMAIL_1] |

**Analogy:** a bank teller who hides your account number whether you write it in digits, say it
out loud, or say it in Hindi.

Already there from Step 8: Devanagari digits (९८७६५४३२१०) count as digits.

## How: [guardrails/pii.py](../../backend/src/tomato/gateway/guardrails/pii.py)

1. **Number words → digits.** Each digit has its Hindi (नौ), Hinglish (nau) and English (nine) words,
   with common spellings (पांच / पाँच, chhe / chhah). "double"/"triple" (डबल / ट्रिपल) repeat the next digit.
   Plain digit groups ("98765") can be mixed in.
2. **Find runs.** A run is two or more of those pieces in a row, separated by spaces, commas or hyphens.
3. **Look inside the run** for the longest stretch, from the earliest start, that spells:
   - a **mobile**: 10 digits starting 6–9, optionally after 0 or 91; or
   - an **Aadhaar**: 12 digits starting 2–9 with a valid **Verhoeff checksum**.

   It must also contain at least one spoken word. Plain digits are already handled by the Step 8 rules.
4. **Same number, same label.** "nau aath …" and "98…" both become `[PHONE_1]`, because the label key
   is the digits.

Emails: the "spoken email" rule now also accepts the Hindi words एट (at) and डॉट (dot), जीमेल (gmail)
and कॉम (com), and the Indian-English "at the rate (of)". It still accepts only known mail providers.

**Design (Strategy pattern):** every rule now has one method, `apply(text, run)`. The regex rules
(`PiiPattern`) and the new `SpokenNumbers` rule plug into the same list, `PII_RULES`, and the
redactor just runs them in order. `SpokenNumbers` runs last, after the digit rules have already
replaced plain numbers.

## Why normal Hindi isn't redacted
"do" (two) and "sat" (seven) are also English words, and "दो तीन दिन" means "two or three days".
A run counts only if **10–12 of its digits form a valid mobile or Aadhaar**:

| Text | Result |
|---|---|
| do teen din mein refund do | unchanged (only 2 digits in a row) |
| I sat at the char table with do friends | unchanged |
| one two three four five six seven eight nine zero | unchanged (1234567890 starts with 1: not a mobile) |
| दोस्त नौकरी सातवां | unchanged (whole words only) |
| order ek, phone nine eight … zero, one more thing | order ek, phone [PHONE_1], one more thing |

## A Hindi boundary bug, fixed
Python's `\w` does not count Hindi vowel signs (ा ो ौ ं) as letters. So a "whole word" check could
start in the middle of a Hindi word. A blocked topic "दो" matched inside "बादो". The PII rules and
the blocked-topic matcher now treat the whole Devanagari block as letters. Hindi blocked topics
(क्रिप्टो, सट्टा) work as whole words.

## Cost on the hot path
Measured on a 4 KB prompt: all PII rules went from 1.8 ms to 2.3 ms (+0.5 ms). That's small next to
the G2 budget of 50 ms.

## Trade-offs and limits
- **Digit by digit only.** Hindi has a separate word for every number from 0 to 99 (अट्ठानवे = 98),
  and English has "ninety eight". Those aren't parsed. That would need a number-words parser, and
  voice-to-text usually writes phone numbers digit by digit anyway.
- **Over-redaction is possible.** Counting down "nine eight … one zero" is a valid mobile shape and
  gets hidden. We prefer hiding too much to leaking.
- **Names and addresses** (in any script) are still not detected. The upgrade is an NER model (e.g.
  Presidio, or IndicNER for Hindi) in the trace worker, off the hot path.

## Tests
- [tests/test_pii.py](../../backend/tests/test_pii.py), section 8: spoken numbers in all three
  languages, mixed digits and words, double/triple, long runs, same label for both forms, normal Hindi
  left alone, Hindi emails, a full Hindi sentence, trace previews, and the provider never seeing it
  through the gateway.
- [tests/test_blocked_topics.py](../../backend/tests/test_blocked_topics.py): Hindi topics, whole words only.
- Full suite: **392 passed, 1 xfailed**.
