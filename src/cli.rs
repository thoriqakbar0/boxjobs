//! Reads the command line by the same rules as Python's argparse, which agents' scripts rely on.

use std::ffi::{OsStr, OsString};
use std::os::unix::ffi::{OsStrExt, OsStringExt};

use crate::G;
use crate::queue::KINDS;
use crate::text::{Text, quoted};

const HELP: &str = include_str!("help.txt");

/// Every option and argument. Each command uses some of them.
#[derive(Debug, Default)]
pub struct Args {
    pub action: &'static str,
    pub argv: Vec<OsString>,
    pub cpu: i64,
    /// None if `run` should choose it.
    pub mem: Option<u64>,
    pub kind: Option<&'static str>,
    pub why: Text,
    pub id: i64,
    pub force: bool,
    pub mount: Option<Text>,
    pub disk: Option<u64>,
    pub keep: bool,
    pub hours: f64,
    pub name: String,
    pub port: i64,
    pub service: Text,
}

#[derive(Debug)]
pub enum Stop {
    Help(&'static str),
    /// A command to show the usage of, and what was wrong.
    Wrong(&'static str, String),
}

struct Command {
    name: &'static str,
    options: &'static [&'static str],
    arguments: &'static [&'static str],
}

const COMMANDS: [Command; 15] = [
    command("run", &["--cpu", "--mem", "--why", "--kind"], &["argv"]),
    command("submit", &["--cpu", "--mem", "--why", "--kind"], &["argv"]),
    command("wait", &[], &["id"]),
    command("logs", &[], &["id"]),
    command("cancel", &["--force"], &["id"]),
    command(
        "up",
        &["--cpu", "--mem", "--why", "--mount", "--disk", "--keep", "--hours", "--force"],
        &["name"],
    ),
    command("renew", &["--hours", "--force"], &["name"]),
    command("down", &["--force"], &["name"]),
    command("rm", &["--force"], &["name"]),
    command("expose", &["--force"], &["name", "port"]),
    command("port", &[], &["service"]),
    command("ports", &[], &[]),
    command("disk", &[], &[]),
    command("list", &[], &[]),
    command("status", &[], &[]),
];

const fn command(
    name: &'static str,
    options: &'static [&'static str],
    arguments: &'static [&'static str],
) -> Command {
    Command { name, options, arguments }
}

fn help(name: &str) -> &'static str {
    let title = format!("===== {name}\n");
    let from = HELP.find(&title).map_or(0, |at| at + title.len());
    let rest = &HELP[from..];
    &rest[..rest.find("===== ").unwrap_or(rest.len())]
}

/// What to print on stderr for a wrong command line.
pub fn complaint(name: &str, problem: &str) -> String {
    let program = if name == "boxjobs" { name.to_owned() } else { format!("boxjobs {name}") };
    let usage = help(name).split("\n\n").next().unwrap_or_default();
    format!("{usage}\n{program}: error: {problem}")
}

enum Kind<'a> {
    Argument,
    /// Options it could mean, and the text after `=`.
    Option(Vec<&'static str>, Option<&'a OsStr>),
}

fn kind<'a>(arg: &'a OsStr, options: &[&'static str]) -> Kind<'a> {
    let bytes = arg.as_bytes();
    if !bytes.starts_with(b"-") || bytes.len() == 1 {
        return Kind::Argument;
    }
    let all = || ["-h", "--help"].into_iter().chain(options.iter().copied());
    if let Some(exact) = all().find(|o| *o == arg) {
        return Kind::Option(vec![exact], None);
    }
    let equals = bytes.iter().position(|b| *b == b'=');
    let (flag, value) = match equals {
        Some(at) => (&bytes[..at], Some(OsStr::from_bytes(&bytes[at + 1..]))),
        None => (bytes, None),
    };
    if let Some(exact) = all().find(|o| o.as_bytes() == flag) {
        return Kind::Option(vec![exact], value);
    }
    let close: Vec<_> = all()
        .filter(|o| o.as_bytes().starts_with(flag) || *o == "-h" && bytes.starts_with(b"-h"))
        .collect();
    let number = match bytes[1..] {
        [b'.', digit, ..] | [digit, ..] => digit.is_ascii_digit(),
        _ => false,
    };
    if close.is_empty() && (number || bytes.contains(&b' ')) {
        return Kind::Argument;
    }
    Kind::Option(close, value)
}

/// Drop what Python's `int` and `float` ignore: outer spaces and single underscores in digits.
fn plain_number(value: &OsStr) -> Option<String> {
    let text = value.to_str()?.trim();
    let bytes = text.as_bytes();
    let digit = |at: Option<&u8>| at.is_some_and(u8::is_ascii_digit);
    let fine = (0..bytes.len())
        .all(|i| bytes[i] != b'_' || i > 0 && digit(bytes.get(i - 1)) && digit(bytes.get(i + 1)));
    fine.then(|| text.replace('_', ""))
}

fn whole(value: &OsStr) -> Result<i64, String> {
    let bad = || format!("invalid int value: {}", quoted(value));
    let text = plain_number(value).ok_or_else(bad)?;
    let digits = text.strip_prefix(['+', '-']).unwrap_or(&text);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(bad());
    }
    // Nothing here is near the limit, so a larger number only needs to stay too large.
    Ok(text.parse().unwrap_or(if text.starts_with('-') { i64::MIN } else { i64::MAX }))
}

fn hours(value: &OsStr) -> Result<f64, String> {
    let number = plain_number(value).and_then(|t| t.parse::<f64>().ok());
    // An endless lease can't be saved or shown as a date.
    let number = number.filter(|n| n.is_finite());
    number.ok_or_else(|| format!("invalid float value: {}", quoted(value)))
}

fn memory(value: &OsStr) -> Result<u64, String> {
    let bad = || "use bytes or a binary suffix like 512M or 4G".to_owned();
    let text = value.to_str().ok_or_else(bad)?;
    let digits = text.trim_end_matches(|c: char| c.is_ascii_alphabetic());
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(bad());
    }
    let power = match &text[digits.len()..] {
        "" => 0,
        "K" | "k" => 1,
        "M" | "m" => 2,
        "G" | "g" => 3,
        "T" | "t" => 4,
        _ => return Err(bad()),
    };
    Ok(digits.parse().unwrap_or(u64::MAX).saturating_mul(1024u64.pow(power)))
}

fn kind_of_job(value: &OsStr) -> Result<&'static str, String> {
    let names = KINDS.map(|(name, _)| name);
    let found = names.into_iter().find(|name| *name == value);
    let choices = names.join(", ");
    found.ok_or_else(|| format!("invalid choice: {} (choose from {choices})", quoted(value)))
}

impl Args {
    fn set(&mut self, field: &str, value: &OsStr) -> Result<(), String> {
        match field {
            "--cpu" => self.cpu = whole(value)?,
            "--mem" => self.mem = Some(memory(value)?),
            "--kind" => self.kind = Some(kind_of_job(value)?),
            "--why" => self.why = Text::new(value),
            "--mount" => self.mount = Some(Text::new(value)),
            "--disk" => self.disk = Some(memory(value)?),
            "--hours" => self.hours = hours(value)?,
            "id" => self.id = whole(value)?,
            "name" => self.name = value.to_string_lossy().into_owned(),
            "port" => self.port = whole(value)?,
            _ => self.service = Text::new(value),
        }
        Ok(())
    }
}

pub fn parse(args: &[OsString]) -> Result<Args, Stop> {
    let wrong = |problem: String| Stop::Wrong("boxjobs", problem);
    let mut unknown: Vec<&OsStr> = Vec::new();
    let mut at = 0;
    let mut literal = false;
    let command = loop {
        let Some(arg) = args.get(at) else {
            return Err(wrong("the following arguments are required: action".into()));
        };
        at += 1;
        if !literal && arg == "--" {
            literal = true;
            continue;
        }
        let (found, value) = match kind(arg, &[]) {
            Kind::Option(found, value) if !literal => (found, value),
            _ => {
                let names = COMMANDS.map(|c| c.name).join(", ");
                let problem = "argument action: invalid choice";
                break COMMANDS.iter().find(|c| c.name == arg).ok_or_else(|| {
                    wrong(format!("{problem}: {} (choose from {names})", quoted(arg)))
                })?;
            }
        };
        match only(arg, &found).map_err(wrong)? {
            Some(_) => return Err(asked_for_help("boxjobs", value)),
            None => unknown.push(arg),
        }
    };
    let parsed = parse_command(command, &args[at..], &mut unknown)?;
    if unknown.is_empty() {
        return Ok(parsed);
    }
    let list: Vec<_> = unknown.iter().map(|a| a.to_string_lossy()).collect();
    Err(wrong(format!("unrecognized arguments: {}", list.join(" "))))
}

fn asked_for_help(command: &'static str, value: Option<&OsStr>) -> Stop {
    match value {
        Some(v) => {
            let v = quoted(v);
            Stop::Wrong(command, format!("argument -h/--help: ignored explicit argument {v}"))
        }
        None => Stop::Help(help(command)),
    }
}

/// The one option that was meant, or None if there is no such option.
fn only(given: &OsStr, found: &[&'static str]) -> Result<Option<&'static str>, String> {
    match found {
        [] => Ok(None),
        [one] => Ok(Some(one)),
        _ => {
            let given = given.to_string_lossy();
            Err(format!("ambiguous option: {given} could match {}", found.join(", ")))
        }
    }
}

/// Reads the words after a command's name.
struct Reader<'a> {
    command: &'static Command,
    words: &'a [OsString],
    at: usize,
    out: Args,
    /// Arguments still to come.
    wanted: std::slice::Iter<'static, &'static str>,
    /// Whether the last word was one of those arguments.
    filled: bool,
    /// Whether `--` has been seen, so nothing after it is an option.
    literal: bool,
}

impl<'a> Reader<'a> {
    fn set(&mut self, field: &str, value: &OsStr) -> Result<(), String> {
        self.out.set(field, value).map_err(|e| format!("argument {field}: {e}"))
    }

    /// Returns whether the word was used.
    fn argument(&mut self, word: &OsStr) -> Result<bool, String> {
        self.at += 1;
        if !self.literal && word == "--" {
            self.literal = true;
            // It belongs to the argument beside it, if there is one.
            let more = self.at < self.words.len();
            let next = self.wanted.as_slice().first();
            return Ok(self.filled || next.is_some_and(|field| *field == "service" || more));
        }
        let field = self.wanted.next();
        self.filled = field.is_some();
        if let Some(field) = field {
            self.set(field, word)?;
        }
        Ok(self.filled)
    }

    fn option(&mut self, option: &str, value: Option<&OsStr>) -> Result<(), String> {
        let flag = match option {
            "--keep" => &mut self.out.keep,
            "--force" => &mut self.out.force,
            _ => {
                let value = value.or_else(|| self.next_value());
                let missing = || format!("argument {option}: expected one argument");
                return self.set(option, value.ok_or_else(missing)?);
            }
        };
        if let Some(v) = value {
            return Err(format!("argument {option}: ignored explicit argument {}", quoted(v)));
        }
        *flag = true;
        Ok(())
    }

    fn next_value(&mut self) -> Option<&'a OsStr> {
        let word = self.words.get(self.at)?;
        if word == "--" || matches!(kind(word, self.command.options), Kind::Option(..)) {
            return None;
        }
        self.at += 1;
        Some(word)
    }

    fn missing(self) -> Result<Args, String> {
        let left: Vec<_> =
            self.wanted.filter(|w| !matches!(**w, "argv" | "service")).copied().collect();
        if left.is_empty() {
            return Ok(self.out);
        }
        Err(format!("the following arguments are required: {}", left.join(", ")))
    }
}

fn parse_command<'a>(
    command: &'static Command,
    words: &'a [OsString],
    unknown: &mut Vec<&'a OsStr>,
) -> Result<Args, Stop> {
    let wrong = |problem: String| Stop::Wrong(command.name, problem);
    let (cpu, mem) = match command.name {
        "run" => (4, None),
        "up" => (4, Some(4 * G)),
        _ => (1, Some(G)),
    };
    let out = Args {
        action: command.name,
        cpu,
        mem,
        hours: 8.0,
        service: Text::new("web"),
        ..Args::default()
    };
    let wanted = command.arguments.iter();
    let mut reader = Reader { command, words, at: 0, out, wanted, filled: false, literal: false };
    while let Some(word) = words.get(reader.at) {
        let kind = if reader.literal || word == "--" {
            Kind::Argument
        } else {
            kind(word, command.options)
        };
        let Kind::Option(found, value) = kind else {
            if matches!(command.name, "run" | "submit") {
                let from = reader.at + usize::from(word == "--");
                reader.out.argv = words[from..].to_vec();
                return Ok(reader.out);
            }
            if !reader.argument(word).map_err(wrong)? {
                unknown.push(word);
            }
            continue;
        };
        reader.at += 1;
        reader.filled = false;
        match only(word, &found).map_err(wrong)? {
            None => unknown.push(word),
            Some("-h" | "--help") => return Err(asked_for_help(command.name, value)),
            Some(option) => reader.option(option, value).map_err(wrong)?,
        }
    }
    reader.missing().map_err(wrong)
}

/// The last part of a path, as Python's `Path.name` gives it.
pub fn base_name(path: &OsStr) -> Text {
    let mut parts = path.as_bytes().split(|b| *b == b'/');
    let last = parts.rfind(|part| !part.is_empty() && *part != b".");
    Text(OsString::from_vec(last.unwrap_or_default().to_vec()))
}

#[cfg(test)]
mod tests {
    use serde_json::{Value, json};

    use super::*;

    fn outcome(args: &[OsString]) -> Value {
        let a = match parse(args) {
            Ok(a) => a,
            Err(Stop::Help(text)) => return json!({"code": 0, "out": text, "err": ""}),
            Err(Stop::Wrong(name, problem)) => {
                return json!({"code": 2, "out": "", "err": complaint(name, &problem) + "\n"});
            }
        };
        let all = json!({
            "action": a.action, "argv": a.argv.iter().map(Text::new).collect::<Vec<_>>(),
            "cpu": a.cpu, "mem": a.mem, "kind": a.kind, "why": a.why, "id": a.id, "force": a.force,
            "mount": a.mount, "disk": a.disk, "keep": a.keep, "hours": a.hours,
            "name": a.name, "port": a.port, "service": a.service,
        });
        let used = COMMANDS.iter().find(|c| c.name == a.action).unwrap();
        let used = used.options.iter().chain(used.arguments).map(|n| n.trim_start_matches('-'));
        let fields = used.chain(["action"]).map(|n| (n.to_owned(), all[n].clone())).collect();
        json!({"ok": Value::Object(fields)})
    }

    /// Each line is a command line and what the Python version's argparse did with it.
    /// `CLI_CASES` can name a larger file.
    #[test]
    fn agrees_with_argparse() {
        let file = std::env::var("CLI_CASES").map(|path| std::fs::read_to_string(path).unwrap());
        let cases = file.as_deref().unwrap_or(include_str!("cli-cases.jsonl"));
        let mut wrong = Vec::new();
        for line in cases.lines() {
            #[derive(serde::Deserialize)]
            struct Case {
                args: Vec<Text>,
            }
            let case: Case = serde_json::from_str(line).unwrap();
            let args: Vec<_> = case.args.into_iter().map(|a| a.0).collect();
            // Bytes that aren't UTF-8 are only compared by eye, as Value can't hold them.
            let Ok(mut want) = serde_json::from_str::<Value>(line) else { continue };
            want.as_object_mut().unwrap().remove("args");
            let got = outcome(&args);
            if got != want && !same_numbers(&got, &want) {
                wrong.push(format!("{args:?}\n  got  {got}\n  want {want}"));
            }
        }
        assert!(wrong.is_empty(), "{} differ\n{}", wrong.len(), wrong.join("\n"));
    }

    /// Python gives the default 8 hours as a whole number.
    fn same_numbers(got: &Value, want: &Value) -> bool {
        let mut want = want.clone();
        if let Some(hours) = want.pointer_mut("/ok/hours") {
            *hours = json!(hours.as_f64());
        }
        *got == want
    }
}
