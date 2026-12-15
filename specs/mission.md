# Mission

Pi Job Application Agent is a self-hosted agent that takes the repetitive work out of job applications. It reads a candidate's resume, evaluates jobs, drafts answers to application questions, and fills in the forms, without ever claiming something that isn't true.

## Who it's for

One job seeker running the app for themselves on their own hardware, such as a Raspberry Pi 5 or a laptop. It is not a multi-user service.

## The problem

Applying for jobs means re-entering the same facts into slightly different forms and rewriting the same answers. Tools that automate this often send generic or inaccurate answers, and they require handing personal data to a third party.

## What it does

1. **Knows the candidate.** Builds a profile from a resume, supporting documents, and manual edits.
2. **Evaluates jobs.** Scores each job against the profile, so effort goes to the ones that fit.
3. **Drafts answers.** Answers application questions from the profile and shows the evidence behind each answer.
4. **Fills applications.** Drives a real browser through supported applicant tracking systems (ATS).
5. **Keeps a record.** Logs every status change, so the candidate can see what happened to each application.

## Principles

- **Truth first.** Never invent qualifications, experience, education, dates, or work authorization. If the profile doesn't support an answer, say so and ask the candidate.
- **The candidate decides.** Every answer is reviewed by the candidate, and nothing is submitted without their approval. Automatic submission stays off by default.
- **Private by default.** Profile data, documents, and browser sessions stay on the candidate's machine. The only services that receive any of it are the LLM endpoint they configure and the sites they apply to.
- **Respect the sites.** Follow each site's rules. Never bypass CAPTCHAs or other bot checks; hand over to the candidate instead.
- **Fail visibly.** Stop with a recorded reason rather than guess. Never risk submitting the same application twice.
- **Stay small.** Everything must run on a Raspberry Pi 5 with 8 GB of RAM.

## Out of scope

- Multiple users, accounts, or hosted deployments.
- Mass-applying to jobs regardless of fit.
- CAPTCHA solving or bot-detection evasion.

## What success looks like

- The candidate can go from a job URL to a filled, ready-to-review application without retyping facts already in their profile.
- Every submitted answer can be traced to evidence in the profile or to the candidate's own edit.
- No application is submitted twice or without approval.
