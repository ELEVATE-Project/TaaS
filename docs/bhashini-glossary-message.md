# Message to the Bhashini team: glossary request

Written for: the Bhashini team (non-technical wording on purpose). Send it together with the filled glossary sheet
(the Bhashini template with one row; see "Attachment" at the end).

Subject: Request to add a word to the Bhashini glossary (Kannada to English)

Hello Bhashini team,

We use Bhashini to translate answers of a youth survey (1 Million Voices, run by Shiksha Lokam) from Indian languages into English.
We call the translation service with the model `bhashini/bodhan/Indic-trans-v4`.

**The problem.** The Kannada word ವ್ಯವಸಾಯ (vyavasaya) means farming or agriculture. Bhashini translates it as "business". We saw this in
4 of the 5 answers where the word appears, both when the answer is the single word and inside a sentence. Two other Bhashini
models (`ai4bharat/indictrans-v2-all-gpu--t4` and `bhashini/iiith/nmt-all`) translate the same word correctly.

**What we are asking.** Please add the word to your glossary so that it is translated as "farming" (or "agriculture").

**What we send.** The attached sheet is your glossary template, filled in: one row, English term "farming", Kannada column "ವ್ಯವಸಾಯ".
We expect to send more words like this over time, and we have a small service that produces the sheet in your format.

**Our questions** (so that we send it the way you need it):

1. Is the template as we filled it what you want: one sheet, one English term per row, one column per language?
2. If one English term has two spellings in the same language, do you want both in the same cell (and with which separator), or one
   extra row for each spelling?
3. Our problem is in the direction Kannada to English, but your template has English on the left. Does the glossary also work when
   translating from an Indian language into English?
4. Which of your translation models will use the glossary (`bhashini/bodhan/Indic-trans-v4`, `ai4bharat/indictrans-v2-all-gpu--t4`,
   `bhashini/iiith/nmt-all`)?
5. How should we send it (email or a portal), who reviews it, how long does it usually take, and how will you tell us when the words
   are live?
6. Is there a limit on the number of words or on the length of a word, and can we test a glossary before it goes live?

Thank you,
<name>, Shiksha Lokam

Attachment: the filled template (`BHASHINI - GLOSSARY DATA TEMPLATE.xlsx`, one row).
