"""
Checks the scrapers without Telegram.
Runs each scraper once and prints how many vacancies it found plus the first 2.

On GitHub: Actions tab -> "Vakansiya bot" -> Run workflow -> choose "test".
On your own computer:  python test_scrapers.py           (all sites)
                       python test_scrapers.py boss.az   (one site)
"""

import logging
import sys

import scrapers

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")


def main():
    names = sys.argv[1:] or list(scrapers.SCRAPERS)
    working = 0
    for name in names:
        print(f"\n=== {name} ===")
        if name not in scrapers.SCRAPERS:
            print(f"Unknown site. Choose from: {', '.join(scrapers.SCRAPERS)}")
            continue
        try:
            vacancies = scrapers.run_site(name)
        except Exception as error:
            print(f"FAILED: {type(error).__name__}: {error}")
            continue
        working += 1
        print(f"Found {len(vacancies)} vacancies")
        without_company = sum(1 for v in vacancies if not v["company"])
        without_date = sum(1 for v in vacancies if not v["date"])
        if without_company or without_date:
            print(f"  (missing company: {without_company}, missing date: {without_date})")
        for v in vacancies[:2]:
            print(f"  - title:   {v['title']}")
            print(f"    company: {v['company'] or '(none)'}")
            print(f"    date:    {v['date'] or '(none)'}")
            print(f"    salary:  {v['salary'] or '(none)'}")
            print(f"    url:     {v['url']}")
    print(f"\n{working} of {len(names)} site(s) working.")


if __name__ == "__main__":
    main()
