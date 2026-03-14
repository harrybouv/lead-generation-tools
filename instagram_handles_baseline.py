import pandas as pd
import requests
import time


def load_input():
    df = pd.read_csv("emails.csv")  # change to real csv supplied
    df = df.dropna(subset=["email"])
    df = df[df["email"].apply(lambda x: isinstance(x, str))]
    df = df[df["email"].str.strip() != ""]
    df["email"] = df["email"].str.lower()
    df["email"] = df["email"].str.strip()
    df = df[df["email"].str.count("@") == 1]
    return df


def extract_company_guess(df):
    company_guesses = []
    for email in df["email"]:
        company_guess = email.split("@")[1].split(".")[0]
        company_guesses.append(company_guess)

    df["company_guess"] = company_guesses


def classify_email(df):
    types = []
    personal_domains = [
        "gmail", "googlemail", "yahoo", "hotmail", "outlook",
        "live", "aol", "icloud", "protonmail"
    ]

    for company_guess in df["company_guess"]:
        if company_guess in personal_domains:
            email_type = "personal"
        else:
            email_type = "business"

        types.append(email_type)

    df["type"] = types


def check_instagram(session, handle):
    url = f"https://www.instagram.com/{handle}/"

    try:
        response = session.get(url, timeout=5)

        if response.status_code == 200:
            return {"handle": handle, "profile_url": url}
        else:
            return None

    except requests.RequestException:
        return None

    finally:
        time.sleep(0.1)


def main():
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    start = time.perf_counter()  # timer for testing

    df = load_input()
    extract_company_guess(df)
    classify_email(df)

    business_df = df[df["type"] == "business"].copy()
    unique_companies = business_df["company_guess"].unique()

    results = {}
    for candidate_handle in unique_companies:
        results[candidate_handle] = check_instagram(session, candidate_handle)

    business_df["handle"] = business_df["company_guess"].map(
        lambda company: results[company]["handle"] if results[company] is not None else None
    )

    business_df["url"] = business_df["company_guess"].map(
        lambda company: results[company]["profile_url"] if results[company] is not None else None
    )

    business_df["match_status"] = business_df["handle"].apply(
        lambda x: "matched" if pd.notna(x) else "not_found"
    )

    business_df.to_csv("instagram_matches.csv", index=False)

    session.close()

    end = time.perf_counter()  # timer for testing
    print("Runtime:", round(end - start, 1), "seconds")


if __name__ == "__main__":
    main()