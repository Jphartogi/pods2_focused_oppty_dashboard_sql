# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users
Account managers (AMs) in the PODS 2 sales team of an Indonesian B2B telecom company (Engine 1), plus their PODS Lead and management. AMs update the dashboard themselves: every opportunity, leads, and a daily/weekly log of visits, calls and blockers. Used mostly on a laptop at a desk, with quick logging on a phone between meetings. Indonesian business English; money in IDR (millions/billions).

## Product Purpose
A single, trusted place where the sales team records what is happening on each opportunity and account, plans the week, and reports progress, so the Monday weekly plan meeting and management reviews run from the dashboard instead of spreadsheets and chat. Success: AMs update it in seconds, nothing lives only in Excel or WhatsApp, and the PODS Lead can see who is ready and what is blocked.

## Positioning
Built around this team's actual rhythm: Monday weekly plan (Review, Plan, Blocker), account visit cadence by priority, and Salesforce as the pipeline source of truth. Not a generic CRM.

## Operating Context
Weekly plan meeting every Monday 09:00 (60 min, 7 min per AM). Salesforce is the source for pipeline numbers; the dashboard is the evidence for plans and results. Monthly performance workbook (ACH) uploaded by an admin. Roles: admin, management (read only), account manager (own data only). Deployed with Docker, Flask and Postgres at pods2.jphartogi.com.

## Capabilities and Constraints
Opportunity tracker (stages, progress, revenue, quarters), Accounts and Visits (calendar, priority accounts, daily log, team week), Weekly meeting, Pipeline analytics, Performance, Management view, settings and lists, API keys. Single-file front end (Tailwind CDN, Chart.js, Tabulator, Choices.js, Font Awesome). Leads: a new lightweight Lead stage before an opportunity (decided with the user). Must stay one HTML file served by Flask, no build step unless added deliberately.

## Brand Commitments
Product name "Dashboard Tracker" with the PODS-2 mark (black and brass). The user likes Inter for text and wants Google Cloud, AWS or Salesforce level clarity and readability. Binding: Inter. Standing preference (chosen 2026-12-03 at the direction round): the standard enterprise-software canon, as in Google Cloud Console, AWS Console and Salesforce Lightning, played straight at full craft: white top bar, light left navigation, one blue action color, neutral cards, dense readable data at 13px. No novelty costume.

## Evidence on Hand
Real data lives in the user's Postgres; this repo has seed accounts and logos in seed/. No customer testimonials or metrics to be invented.

## Product Principles
1. Entry before display: the fastest path to log an update beats the prettiest chart.
2. One source per fact; the dashboard shows what Salesforce and the team plan agree on.
3. Calm, stable, trustworthy: the interface should feel like enterprise software people rely on.
4. Every screen answers "what do I need to do today or this week".

## Accessibility & Inclusion
WCAG AA contrast, visible keyboard focus, readable at normal laptop sizes, usable on a phone. Light and dark themes.
