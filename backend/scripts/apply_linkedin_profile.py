"""One-off: load the owner's real profile (from the resume) into the LinkedIn writer.

Usage (from the backend folder):

    python -m scripts.apply_linkedin_profile --dry-run    # show what would change
    python -m scripts.apply_linkedin_profile              # write it

It does two things, and is safe to run again (it updates, never duplicates):
  1. Saves the experience and projects as profile entries. The writer may state these as fact and nothing else about the owner.
  2. Sets the personal profile's voice, audience, notes, "about" facts and first comment in the LinkedIn settings.
Everything else in the settings (times, models, company page, colours) is left as it is. The running platform reads both
from the database on its next post, so no restart is needed.

Only facts from the resume are used. Edit the text below if something is not true before you run it.
"""

import asyncio
import sys

from sqlalchemy import select

from app.db import SessionLocal
from app.linkedin import engine as li_engine
from app.linkedin.schemas import LinkedInSettings
from app.models import ProfileItem

# (kind, title, content). Kinds the writer reads: bio, skill, project.
ITEMS: list[tuple[str, str, str]] = [
    (
        "bio",
        "Full Stack Developer",
        "Builds SaaS products and web applications from the first screen to the production server. Based in Lahore, Pakistan. "
        "Has delivered 10+ freelance projects for clients in the UK, Saudi Arabia and Pakistan. Performance work has cut page load times by 25-35%. "
        "BSc Computer Science, University of Engineering and Technology (UET), Lahore.",
    ),
    (
        "project",
        "Legal Sparrow (AI legal platform, UK client)",
        "Sole developer of a production AI legal SaaS platform for a UK client, April 2026 to present. Built all 6 modules end to end on Next.js, "
        "FastAPI and Supabase/pgvector: RAG Chat, Case Law Summarization, Argument Generation, Evidence Analysis, Draft Automation and Contract Risk "
        "Assessment. Designed the agentic RAG pipeline (LangGraph, hybrid retrieval, confidence scoring, hallucination checks) that reduces a 200+ page "
        "case review from hours to seconds. Deployed the full stack on a self-managed VPS using Nginx, Gunicorn and PM2.",
    ),
    (
        "bio",
        "Experience: Kodeark (Jan 2026 to Apr 2026)",
        "Full Stack Developer in Lahore. Shipped 20+ features across full stack web apps (Next.js, React, Node.js, TypeScript, MongoDB) and cut page "
        "load times by 30%+ through performance tuning and SEO work. Built REST APIs, JWT/OAuth, RBAC and Socket.io real-time updates. Integrated "
        "Stripe billing, AWS S3 and Cloudinary file storage across multi-role platforms.",
    ),
    (
        "bio",
        "Experience: Freelance, international clients (Apr 2022 to Nov 2025)",
        "Delivered 10+ full-stack apps (Next.js, React, Node.js, TypeScript, MongoDB) for international clients, with REST APIs, JWT/OAuth "
        "authentication and payment integrations. Across this work the platforms served 1,000+ monthly active users.",
    ),
    (
        "project",
        "Real estate website (Saudi Arabia)",
        "Built the website for a real estate business (sndalarkan.com).",
    ),
    (
        "project",
        "Dua Welfare Society (Pakistan)",
        "Integrated the PayFast payment gateway so the organisation can accept online payments (duawelfaresociety.com).",
    ),
    (
        "project",
        "What's On in Brighton (UK)",
        "Worked on an events website: Events Manager setup, ad placements and responsive layout fixes (whatsoninbrighton.com).",
    ),
    (
        "project",
        "Seasonistas (recruitment platform)",
        "Full-stack recruitment platform with job listings, talent search, resume generation, application tracking and real-time messaging, "
        "plus role-based access and an admin dashboard.",
    ),
    (
        "project",
        "Kaezu (multi-vendor marketplace)",
        "Multi-vendor marketplace where vendors manage listings and track performance, with secure checkout and smart product discovery for shoppers.",
    ),
    (
        "skill",
        "Stack",
        "Frontend: React, Next.js, React Native, Tailwind CSS, shadcn/ui, TanStack Query. Backend: Node.js, Express, FastAPI, REST API design, "
        "WebSockets, Socket.io, OAuth 2.0, JWT, RBAC. Databases: MongoDB, PostgreSQL, Redis, Supabase, Prisma, pgvector, Pinecone. "
        "Languages: JavaScript, TypeScript, Python. Cloud and DevOps: AWS (S3, EC2), Docker, Nginx, Linux VPS, PM2, GitHub Actions, CI/CD, Vercel. "
        "AI: LangGraph, RAG pipelines, LLM integration (Gemini/OpenAI), AWS Textract, Amazon Rekognition, OpenCV, vector search. "
        "Payments: Stripe, PayFast.",
    ),
]

PERSONAL = {
    "voice": (
        "A full-stack developer from Lahore who builds SaaS products, web apps and AI features for clients, and writes the way he talks to a colleague. "
        "First person ('I'), plain words, practical and specific, a little opinionated, honest about trade-offs and mistakes. Short sentences. "
        "Teaches before selling; never salesy, never hype, never a corporate tone."
    ),
    "audience": (
        "Founders, product owners and CTOs at startups and small or mid-sized businesses, mostly in the UK and the Gulf, who are building or about to "
        "build a SaaS product, a web app or an AI feature, and who are not always technical. Also developers who want honest engineering advice."
    ),
    "about": (
        "Full stack developer in Lahore, Pakistan. Sole developer of Legal Sparrow, a live AI legal platform for a UK client (RAG, LangGraph, "
        "Next.js, FastAPI, Supabase/pgvector, VPS). 10+ freelance projects for clients in the UK, Saudi Arabia and Pakistan since 2022. "
        "Page load times cut by 25-35% through performance work. Helps with: SaaS and MVPs, AI features (RAG over documents, LLM integrations), "
        "speeding up Next.js/React sites and SEO, REST APIs, login, roles and payments (Stripe, PayFast), deployment (Docker, Nginx, CI/CD, VPS, AWS)."
    ),
    "notes": (
        "Posts should help a founder decide or check something, using only the projects and experience listed in the profile. Good angles: what a "
        "non-technical founder should ask before building an AI feature, why sites are slow and what to fix first, how to scope an MVP, what to check "
        "before hiring a developer, lessons from the listed projects. No politics, religion or gossip, never criticise named people or companies, "
        "never reveal a client's confidential details or name a client. End with a question a founder can answer in one line, or a light invitation "
        "to message if they have the problem."
    ),
    "first_comment": "Building a SaaS product or an AI feature and want a second opinion? Message me here, happy to take a look.",
}

PERSONAL_TITLE = "Full Stack Developer · SaaS & AI"


async def main(dry_run: bool) -> None:
    async with SessionLocal() as session:
        existing = {(i.kind, i.title): i for i in await session.scalars(select(ProfileItem))}
        for kind, title, content in ITEMS:
            row = existing.get((kind, title))
            if row is None:
                print(f"  + profile  [{kind}] {title}")
                session.add(ProfileItem(kind=kind, title=title, content=content, is_active=True))
            elif row.content != content or not row.is_active:
                print(f"  ~ profile  [{kind}] {title}")
                row.content, row.is_active = content, True
            else:
                print(f"  = profile  [{kind}] {title}")

        s, cfg = await li_engine.get_config(session)
        for field, value in PERSONAL.items():
            old = getattr(s.personal, field)
            print(f"  {'=' if old == value else '~'} settings personal.{field}")
            setattr(s.personal, field, value)
        s.personal_title = PERSONAL_TITLE
        # Validate against the same model the dashboard uses (length limits included) before saving.
        cfg.data = LinkedInSettings.model_validate(s.model_dump()).model_dump()

        if dry_run:
            await session.rollback()
            print("\nDry run: nothing was saved.")
        else:
            await session.commit()
            print("\nSaved. The next post uses the new profile.")


if __name__ == "__main__":
    asyncio.run(main("--dry-run" in sys.argv))
