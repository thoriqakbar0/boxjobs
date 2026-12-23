//! Text that may not be valid UTF-8, and the number and date formats the output uses.

use std::ffi::{OsStr, OsString};
use std::fmt;
use std::os::unix::ffi::{OsStrExt, OsStringExt};

use serde::{Deserialize, Deserializer, Serialize, Serializer, de, ser};
use serde_json::value::RawValue;

/// An argument, folder or environment value. Linux allows any bytes in these.
///
/// In saved files a byte that isn't UTF-8 is `\udcXX`, as Python writes it.
#[derive(Clone, Debug, Default, PartialEq, Eq, PartialOrd, Ord)]
pub struct Text(pub OsString);

impl AsRef<OsStr> for Text {
    fn as_ref(&self) -> &OsStr {
        &self.0
    }
}

impl fmt::Display for Text {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.0.display())
    }
}

impl Text {
    pub fn new(value: impl AsRef<OsStr>) -> Self {
        Self(value.as_ref().to_owned())
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub fn json(&self) -> String {
        let inside = escaped(&self.0, |c| match c {
            '"' => "\\\"".into(),
            '\\' => "\\\\".into(),
            // The short forms Python uses. Hashes of this text must match its own.
            '\n' => "\\n".into(),
            '\r' => "\\r".into(),
            '\t' => "\\t".into(),
            '\u{8}' => "\\b".into(),
            '\u{c}' => "\\f".into(),
            ' '..='~' => c.into(),
            _ => c.encode_utf16(&mut [0; 2]).iter().map(|unit| format!("\\u{unit:04x}")).collect(),
        });
        format!("\"{inside}\"")
    }
}

/// Rewrite each character, and each byte that isn't UTF-8 as `\udcXX`.
fn escaped(text: &OsStr, character: impl Fn(char) -> String) -> String {
    let chunks = text.as_bytes().utf8_chunks();
    let parts = chunks.map(|chunk| {
        let valid: String = chunk.valid().chars().map(&character).collect();
        let invalid: String = chunk.invalid().iter().map(|b| format!("\\udc{b:02x}")).collect();
        valid + &invalid
    });
    parts.collect()
}

impl Serialize for Text {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        RawValue::from_string(self.json()).map_err(ser::Error::custom)?.serialize(s)
    }
}

impl<'de> Deserialize<'de> for Text {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Bytes;
        impl de::Visitor<'_> for Bytes {
            type Value = Text;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("a string")
            }
            fn visit_str<E: de::Error>(self, v: &str) -> Result<Text, E> {
                Ok(Text::new(v))
            }
            fn visit_bytes<E: de::Error>(self, v: &[u8]) -> Result<Text, E> {
                Ok(Text(OsString::from_vec(restore(v))))
            }
        }
        // Only the bytes form accepts a lone `\udcXX`.
        d.deserialize_bytes(Bytes)
    }
}

/// Turn each encoded `\udcXX` back into the byte it stands for.
fn restore(v: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(v.len());
    let mut i = 0;
    while i < v.len() {
        // UTF-8 never holds these pairs, because they encode half of a UTF-16 character.
        if v[i] == 0xED && i + 2 < v.len() && matches!(v[i + 1], 0xB2 | 0xB3) {
            out.push((v[i + 1] & 3) << 6 | v[i + 2] & 0x3F);
            i += 3;
        } else {
            out.push(v[i]);
            i += 1;
        }
    }
    out
}

/// The parts between each `mark`.
pub fn split<'a>(text: &'a [u8], mark: &[u8]) -> Vec<&'a [u8]> {
    let mut parts = Vec::new();
    let mut from = 0;
    let mut at = 0;
    while at + mark.len() <= text.len() {
        if text[at..].starts_with(mark) {
            parts.push(&text[from..at]);
            at += mark.len();
            from = at;
        } else {
            at += 1;
        }
    }
    parts.push(&text[from..]);
    parts
}

/// Quote text the way Python's `repr` does.
pub fn quoted(text: &OsStr) -> String {
    let bytes = text.as_bytes();
    let mark = if bytes.contains(&b'\'') && !bytes.contains(&b'"') { '"' } else { '\'' };
    let inside = escaped(text, |c| match c {
        '\n' => "\\n".into(),
        '\r' => "\\r".into(),
        '\t' => "\\t".into(),
        '\\' => "\\\\".into(),
        ' ' => c.into(),
        '\0'..=' ' | '\x7f'..='\u{a0}' | '\u{ad}' => format!("\\x{:02x}", u32::from(c)),
        _ if c == mark => format!("\\{c}"),
        _ => c.into(),
    });
    format!("{mark}{inside}{mark}")
}

/// Format with a number of significant digits and no trailing zeros, like C's `%g`.
pub fn digits(value: f64, precision: usize) -> String {
    let scientific = format!("{value:.*e}", precision - 1);
    let Some((mantissa, exponent)) = scientific.split_once('e') else {
        return scientific;
    };
    let exponent: i32 = exponent.parse().unwrap_or(0);
    let trim = |s: &str| match s.contains('.') {
        true => s.trim_end_matches('0').trim_end_matches('.').to_owned(),
        false => s.to_owned(),
    };
    if exponent < -4 || exponent >= precision as i32 {
        let sign = if exponent < 0 { '-' } else { '+' };
        return format!("{}e{sign}{:02}", trim(mantissa), exponent.abs());
    }
    let places = (precision as i32 - 1 - exponent) as usize;
    trim(&format!("{value:.places$}"))
}

/// Days since 1970 for a date in the Gregorian calendar.
fn days(year: i64, month: i64, day: i64) -> i64 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let of_era = y.rem_euclid(400);
    let of_year = (153 * ((month + 9) % 12) + 2) / 5 + day - 1;
    era * 146_097 + of_era * 365 + of_era / 4 - of_era / 100 + of_year - 719_468
}

/// Show a Unix time as `22 Dec 15:04 UTC`.
pub fn clock(at: f64) -> String {
    const MONTHS: [&str; 12] =
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    let seconds = at.floor() as i64;
    let of_day = seconds.rem_euclid(86_400);
    let shifted = seconds.div_euclid(86_400) + 719_468;
    let of_era = shifted.rem_euclid(146_097);
    let year = (of_era - of_era / 1460 + of_era / 36_524 - of_era / 146_096) / 365;
    let of_year = of_era - (365 * year + year / 4 - year / 100);
    let month = (5 * of_year + 2) / 153;
    let day = of_year - (153 * month + 2) / 5 + 1;
    let name = MONTHS[((month + 2) % 12) as usize];
    let (hour, minute) = (of_day / 3600, of_day / 60 % 60);
    format!("{day:02} {name} {hour:02}:{minute:02} UTC")
}

/// Read a time such as `2026-12-22T15:04:05.123Z` or `...+07:00`, as Incus reports it.
pub fn timestamp(text: &str) -> Option<f64> {
    let number = |from: usize, to: usize| text.get(from..to)?.parse::<i64>().ok();
    let date = days(number(0, 4)?, number(5, 7)?, number(8, 10)?);
    let clock = number(11, 13)? * 3600 + number(14, 16)? * 60 + number(17, 19)?;
    let rest = text.get(19..)?;
    let zone = rest.find(['Z', '+', '-'])?;
    let fraction = match &rest[..zone] {
        "" => 0.0,
        f => format!("0{f}").parse().ok()?,
    };
    let offset = match rest.as_bytes()[zone] {
        b'Z' => 0,
        sign => {
            let hours: i64 = rest.get(zone + 1..zone + 3)?.parse().ok()?;
            let minutes: i64 = rest.get(zone + 4..zone + 6)?.parse().ok()?;
            (hours * 3600 + minutes * 60) * if sign == b'-' { -1 } else { 1 }
        }
    };
    Some((date * 86_400 + clock - offset) as f64 + fraction)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_any_bytes_through_a_saved_file() {
        let raw =
            Text::new(OsStr::from_bytes(b"a\"\\\n\x7f \xc3\xa9 \xf0\x9f\x98\x80 \xff\xed\xb2\x80"));
        // What Python's json.dumps gives for the same argument.
        let saved = r#""a\"\\\n\u007f \u00e9 \ud83d\ude00 \udcff\udced\udcb2\udc80""#;
        assert_eq!(raw.json(), saved);
        assert_eq!(serde_json::from_str::<Text>(saved).unwrap(), raw);
        assert_eq!(serde_json::to_string(&raw).unwrap(), saved);
        let python = r#""tab\t line\n""#;
        assert_eq!(serde_json::from_str::<Text>(python).unwrap(), Text::new("tab\t line\n"));
    }

    #[test]
    fn quotes_like_repr() {
        for (raw, want) in [
            (&b"env"[..], "'env'"),
            (b"it's", "\"it's\""),
            (b"it's \"x\"", r#"'it\'s "x"'"#),
            (b"a\\\n\x01\x7f\xc2\xa0 \xc3\xa9\xff", r"'a\\\n\x01\x7f\xa0 \xc3\udcff'"),
        ] {
            let want = want.replace(r"\xc3", "\u{e9}");
            assert_eq!(quoted(OsStr::from_bytes(raw)), want);
        }
    }

    #[test]
    fn formats_numbers_like_printf() {
        for (value, precision, want) in [
            (34.0, 6, "34"),
            (0.25, 3, "0.25"),
            (0.1953125, 3, "0.195"),
            (0.0, 3, "0"),
            (1000.0, 3, "1e+03"),
            (999.6, 3, "1e+03"),
            (9.5367431640625e-7, 3, "9.54e-07"),
            (0.0001, 3, "0.0001"),
        ] {
            assert_eq!(digits(value, precision), want);
        }
    }

    #[test]
    fn reads_and_shows_times() {
        assert_eq!(timestamp("1970-01-01T00:00:00Z"), Some(0.0));
        assert_eq!(timestamp("0001-01-01T00:00:00Z"), Some(-62_135_596_800.0));
        assert_eq!(timestamp("2024-02-29T12:00:00.5+07:00"), Some(1_709_182_800.5));
        assert_eq!(timestamp("soon"), None);
        assert_eq!(clock(1_709_182_800.0), "29 Feb 05:00 UTC");
        assert_eq!(clock(1_798_761_599.9), "31 Dec 23:59 UTC");
    }
}
