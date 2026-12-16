//! Arbiter's policy gate, in Rust.
//!
//! Same rules, same output as `arbiter/gate.py`, checked by a parity test on every run.
//! Why Rust here: the `regex` crate uses finite automata and guarantees time linear in
//! the input for every pattern. Python's `re` backtracks, so a bad pattern or a hostile
//! payload can make it take exponential time. A gate that every payload passes through
//! should not have that failure mode.
//!
//! Rust's `regex` has no lookaround, which is part of how it keeps that guarantee, so the
//! two Python rules that use lookahead are expressed here as a match plus a check.

use std::sync::OnceLock;

use pyo3::prelude::*;
use regex::Regex;

/// (rule, category, line, masked preview). The matched text itself never leaves this module.
pub type Finding = (String, String, usize, String);

struct Rule {
    name: &'static str,
    category: &'static str,
    re: Regex,
    keep: fn(&str) -> bool,
}

fn always(_: &str) -> bool {
    true
}

/// Python: `sk-(?!ant-)...`. Anthropic keys have their own rule.
fn not_anthropic(m: &str) -> bool {
    !m.starts_with("sk-ant-")
}

/// Python: `(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}`.
fn valid_ssn(m: &str) -> bool {
    let parts: Vec<&str> = m.split('-').collect();
    let (area, group, serial) = (parts[0], parts[1], parts[2]);
    area != "000" && area != "666" && !area.starts_with('9') && group != "00" && serial != "0000"
}

fn rules() -> &'static [Rule] {
    static RULES: OnceLock<Vec<Rule>> = OnceLock::new();
    RULES.get_or_init(|| {
        let r = |name, category, pat: &str, keep: fn(&str) -> bool| Rule {
            name,
            category,
            re: Regex::new(pat).expect("built-in rule compiles"),
            keep,
        };
        vec![
            r("aws_access_key", "secret", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", always),
            r("github_token", "secret", r"\bgh[pousr]_[A-Za-z0-9]{36,}\b", always),
            r("anthropic_key", "secret", r"\bsk-ant-[A-Za-z0-9_\-]{20,}", always),
            r("openai_key", "secret", r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}", not_anthropic),
            r("slack_token", "secret", r"\bxox[abprs]-[A-Za-z0-9-]{10,}", always),
            r("private_key", "secret", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", always),
            r(
                "jwt",
                "secret",
                r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
                always,
            ),
            r(
                "secret_assignment",
                "secret",
                r#"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token)\b['"]?\s*[:=]\s*['"][^'"\s]{8,}['"]"#,
                always,
            ),
            r("email", "pii", r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", always),
            r("us_ssn", "pii", r"\b\d{3}-\d{2}-\d{4}\b", valid_ssn),
        ]
    })
}

fn card_re() -> &'static Regex {
    static CARD: OnceLock<Regex> = OnceLock::new();
    CARD.get_or_init(|| Regex::new(r"\b(?:\d[ -]?){13,19}\b").expect("card rule compiles"))
}

fn mask(text: &str) -> String {
    let head: String = text.chars().take(4).collect();
    format!("{head}********")
}

fn luhn_ok(digits: &str) -> bool {
    let mut total = 0u32;
    for (i, ch) in digits.chars().rev().enumerate() {
        let Some(mut d) = ch.to_digit(10) else {
            return false;
        };
        if !i.is_multiple_of(2) {
            d *= 2;
            if d > 9 {
                d -= 9;
            }
        }
        total += d;
    }
    total.is_multiple_of(10)
}

/// Split lines exactly as Python's `str.splitlines()` does, so line numbers match.
fn splitlines(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut iter = text.char_indices().peekable();
    while let Some((i, c)) = iter.next() {
        let is_break = matches!(
            c,
            '\n' | '\r'
                | '\x0b'
                | '\x0c'
                | '\x1c'
                | '\x1d'
                | '\x1e'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if is_break {
            out.push(&text[start..i]);
            let mut next = i + c.len_utf8();
            if c == '\r' {
                if let Some(&(j, '\n')) = iter.peek() {
                    iter.next();
                    next = j + 1;
                }
            }
            start = next;
        }
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

pub fn scan_text(text: &str) -> Vec<Finding> {
    let mut findings = Vec::new();
    for (idx, line) in splitlines(text).into_iter().enumerate() {
        let lineno = idx + 1;
        for rule in rules() {
            for m in rule.re.find_iter(line) {
                if (rule.keep)(m.as_str()) {
                    findings.push((
                        rule.name.to_string(),
                        rule.category.to_string(),
                        lineno,
                        mask(m.as_str()),
                    ));
                }
            }
        }
        for m in card_re().find_iter(line) {
            let digits: String = m.as_str().chars().filter(|c| c.is_ascii_digit()).collect();
            if (13..=19).contains(&digits.len()) && luhn_ok(&digits) {
                findings.push(("payment_card".into(), "pii".into(), lineno, mask(&digits)));
            }
        }
    }
    findings
}

/// Scan text for secrets and personal data. Returns (rule, category, line, preview) tuples.
#[pyfunction]
fn scan(py: Python<'_>, text: &str) -> Vec<Finding> {
    // Release the GIL: scanning touches no Python objects.
    py.detach(|| scan_text(text))
}

/// Test whether `pattern` matches anywhere in `text`, with the linear-time engine.
/// Used by the benchmark to show the guarantee; ready for configurable rules later.
#[pyfunction]
fn search(pattern: &str, text: &str) -> PyResult<bool> {
    let re =
        Regex::new(pattern).map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
    Ok(re.is_match(text))
}

#[pymodule]
fn arbiter_gate(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(scan, m)?)?;
    m.add_function(wrap_pyfunction!(search, m)?)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rules_in(text: &str) -> Vec<String> {
        scan_text(text).into_iter().map(|f| f.0).collect()
    }

    #[test]
    fn anthropic_key_not_double_counted() {
        assert_eq!(
            rules_in(&format!("sk-ant-api03-{}", "x".repeat(30))),
            ["anthropic_key"]
        );
    }

    #[test]
    fn invalid_ssn_areas_are_skipped() {
        assert!(rules_in("000-12-3456\n666-12-3456\n900-12-3456").is_empty());
        assert_eq!(rules_in("123-45-6789"), ["us_ssn"]);
    }

    #[test]
    fn luhn_filters_cards() {
        assert_eq!(rules_in("4111 1111 1111 1111"), ["payment_card"]);
        assert!(rules_in("4111 1111 1111 1112").is_empty());
    }

    #[test]
    fn preview_hides_the_secret() {
        let f = scan_text("AKIAABCDEFGHIJKLMNOP");
        assert_eq!(f[0].3, "AKIA********");
    }

    #[test]
    fn splitlines_matches_python() {
        assert_eq!(splitlines("a\r\nb\rc\nd\n"), ["a", "b", "c", "d"]);
        assert_eq!(splitlines("a\u{2028}b"), ["a", "b"]);
        assert!(splitlines("").is_empty());
    }
}
