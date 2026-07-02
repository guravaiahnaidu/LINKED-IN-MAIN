"""Entry point for the LinkedIn auto-apply bot."""

from linkedin_bot import LinkedInBot, log


def main() -> None:
    log.info("=" * 60)
    log.info("LinkedIn Auto-Apply Bot starting")
    log.info("=" * 60)

    with LinkedInBot() as bot:
        bot.login()
        bot.apply_to_jobs()
        log.info("Done. Applied to %d new jobs this run.", bot.applied_this_run)


if __name__ == "__main__":
    main()
