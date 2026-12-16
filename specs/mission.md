# Mission

Pi Job Application Agent is a self-hosted agent that takes the repetitive work out of job applications. It reads a candidate's resume, finds and evaluates jobs, answers application questions, and fills in and submits the forms on its own, without ever claiming something that isn't true.

## Who it's for

One job seeker running the app for themselves on their own hardware, such as a Raspberry Pi 5 or a laptop. It is not a multi-user service.

## The problem

Applying for jobs means re-entering the same facts into slightly different forms and rewriting the same answers. Tools that automate this often send generic or inaccurate answers, and they require handing personal data to a third party.

## What it does

1. **Knows the candidate.** Builds a profile from a resume, supporting documents, and manual edits.
2. **Finds jobs.** Searches the job boards and companies the candidate chooses, on a schedule, and keeps the ones that match their filters. The candidate can also add jobs by hand.
3. **Evaluates jobs.** Scores each job against the profile, so effort goes to the ones that fit.
4. **Answers questions.** Answers application questions from the profile and saves the evidence behind each answer.
5. **Applies.** Drives a real browser through supported applicant tracking systems (ATS), from opening the form to submitting it, without waiting for approval.
6. **Keeps a record.** Logs every status change and what was submitted, so the candidate can see what happened to each application.

## Principles

- **Truth first.** Never invent qualifications, experience, education, dates, or work authorization. If the profile doesn't support an answer, say so and ask the candidate.
- **Autonomous by default.** The agent submits applications without asking for approval. It involves the candidate only when it can't continue truthfully or needs them at the browser, and it keeps working on other jobs while it waits. The candidate sets the limits and can stop it at any time.
- **Private by default.** Profile data, documents, and browser sessions stay on the candidate's machine. The only services that receive any of it are the LLM endpoint they configure and the sites they apply to.
- **Respect the sites.** Follow each site's rules when necessary.
- **Fail visibly.** Stop with a recorded reason rather than guess. Never risk submitting the same application twice.
- **Stay small.** Everything must run on a Raspberry Pi 5 with 8 GB of RAM.

## Out of scope

- Multiple users, accounts, or hosted deployments.
- CAPTCHA solving or bot-detection evasion.

## What success looks like

- Once the candidate has set up their profile, search filters, and limits, the agent finds suitable jobs on supported sites and applies to them without any further action, as long as the profile supports every required answer.
- Every submitted answer can be traced to evidence in the profile or to an answer the candidate gave.
- No application is submitted twice, or with a required answer the profile doesn't support.
