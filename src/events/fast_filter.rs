//! Bounded sparse refutation before allocating the dense event problem.
//! Every deduction uses the existing proof vocabulary. Exhaustion is inconclusive.
use super::engine::Limits;
use super::proof::{Arena, Certificate, Cover, Fact, Id, Rule};
use serde::Serialize;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::OnceLock;
use std::time::Instant;

#[derive(Default, Debug, Serialize)]
pub struct Stats {
    pub seconds: f64,
    pub work: usize,
    pub nodes: usize,
    pub refuted: bool,
}

#[derive(Clone, Default)]
struct State {
    members: BTreeMap<usize, Id>,
    member_order: Vec<usize>,
    banned: BTreeMap<usize, Id>,
    ban_checked: HashMap<usize, usize>,
    active: BTreeMap<usize, Id>,
    satisfied: HashSet<usize>,
}

fn small_primes() -> &'static [usize] {
    static PRIMES: OnceLock<Vec<usize>> = OnceLock::new();
    PRIMES.get_or_init(|| {
        let mut primes = vec![];
        for value in 2usize..=2_000_000usize.isqrt() {
            if primes
                .iter()
                .take_while(|&&d| d <= value / d)
                .all(|&d| !value.is_multiple_of(d))
            {
                primes.push(value);
            }
        }
        primes
    })
}

struct Choice {
    sum: usize,
    live: Vec<(usize, usize)>,
    context: Vec<Id>,
}

enum Closure {
    Conflict(Id),
    Quiet(Option<Choice>),
}

struct Filter<'a> {
    n: usize,
    left: usize,
    node_limit: usize,
    nodes: usize,
    limits: &'a Limits,
    arena: Arena,
    primes: HashMap<usize, bool>,
    factors: HashMap<usize, Vec<(usize, usize)>>,
}

impl Filter<'_> {
    fn tick(&mut self) -> Result<(), ()> {
        if self.left == 0 || self.limits.stopped() {
            return Err(());
        }
        self.left -= 1;
        Ok(())
    }

    fn prime(&mut self, value: usize) -> Result<bool, ()> {
        self.tick()?;
        if let Some(&answer) = self.primes.get(&value) {
            return Ok(answer);
        }
        let mut answer = value >= 2;
        for &d in small_primes() {
            if !answer || d > value / d {
                break;
            }
            self.tick()?;
            if value.is_multiple_of(d) {
                answer = false;
            }
        }
        self.primes.insert(value, answer);
        Ok(answer)
    }

    fn domain(&mut self, sum: usize) -> Result<Vec<(usize, usize)>, ()> {
        if let Some(pairs) = self.factors.get(&sum) {
            return Ok(pairs.clone());
        }
        let mut remainder = sum;
        let mut divisors = vec![1];
        for &p in small_primes() {
            if p > remainder / p {
                break;
            }
            self.tick()?;
            let size = divisors.len();
            let mut power = 1;
            while remainder.is_multiple_of(p) {
                self.tick()?;
                remainder /= p;
                power *= p;
                for i in 0..size {
                    divisors.push(divisors[i] * power);
                }
            }
        }
        if remainder > 1 {
            for i in 0..divisors.len() {
                divisors.push(divisors[i] * remainder);
            }
        }
        let mut pairs = divisors
            .into_iter()
            .filter(|&d| d <= sum / d && sum / d <= self.n)
            .map(|d| (d, sum / d))
            .collect::<Vec<_>>();
        pairs.sort_unstable();
        self.factors.insert(sum, pairs.clone());
        Ok(pairs)
    }

    fn ban(&mut self, state: &mut State, scope: usize, value: usize) -> Result<Option<Id>, ()> {
        if let Some(&id) = state.banned.get(&value) {
            return Ok(Some(id));
        }
        let checked = state.ban_checked.get(&value).copied().unwrap_or(0);
        for &a in state.member_order[checked..].iter().rev() {
            let member = state.members[&a];
            let sum = a + value;
            if sum > self.n && self.prime(sum)? {
                let bad = self.arena.add(scope, Fact::Bad(sum), Rule::Empty, vec![]);
                let ban = self
                    .arena
                    .add(scope, Fact::Ban(value), Rule::BadSum, vec![bad, member]);
                state.banned.insert(value, ban);
                return Ok(Some(ban));
            }
        }
        state.ban_checked.insert(value, state.member_order.len());
        Ok(None)
    }

    fn close(&mut self, state: &mut State, scope: usize) -> Result<Closure, ()> {
        loop {
            self.tick()?;
            let before = (state.members.len(), state.banned.len());
            let members = state.members.keys().copied().rev().collect::<Vec<_>>();
            let mut best: Option<Choice> = None;
            let mut seen_sums = HashSet::new();
            let mut forced = false;
            'pairs: for (i, &a) in members.iter().enumerate() {
                for &b in &members[i..] {
                    self.tick()?;
                    let sum = a + b;
                    if state.satisfied.contains(&sum) || !seen_sums.insert(sum) {
                        continue;
                    }
                    let pairs = self.domain(sum)?;
                    if pairs.iter().any(|(d, e)| {
                        state.members.contains_key(d) && state.members.contains_key(e)
                    }) {
                        state.satisfied.insert(sum);
                        continue;
                    }
                    let active = *state.active.entry(sum).or_insert_with(|| {
                        self.arena.add(
                            scope,
                            Fact::Active(sum),
                            Rule::Sum,
                            vec![state.members[&a], state.members[&b]],
                        )
                    });
                    let mut dead = vec![];
                    let mut live = vec![];
                    for (d, e) in pairs {
                        let reason = if let Some(id) = self.ban(state, scope, d)? {
                            Some(id)
                        } else if let Some(id) = self.ban(state, scope, e)? {
                            Some(id)
                        } else if d + e > self.n && self.prime(d + e)? {
                            Some(self.arena.add(scope, Fact::Bad(d + e), Rule::Empty, vec![]))
                        } else {
                            None
                        };
                        if let Some(id) = reason {
                            dead.push(self.arena.add(
                                scope,
                                Fact::Dead(d, e),
                                Rule::Delete,
                                vec![id],
                            ));
                        } else {
                            live.push((d, e));
                        }
                    }
                    if live.is_empty() {
                        let bad = self.arena.add(scope, Fact::Bad(sum), Rule::Empty, dead);
                        return Ok(Closure::Conflict(self.arena.add(
                            scope,
                            Fact::False,
                            Rule::Conflict,
                            vec![active, bad],
                        )));
                    }
                    let mut context = vec![active];
                    context.extend(dead);
                    if let [(d, e)] = live.as_slice() {
                        for &v in [d, e] {
                            if let std::collections::btree_map::Entry::Vacant(entry) =
                                state.members.entry(v)
                            {
                                let id = self.arena.add(
                                    scope,
                                    Fact::Member(v),
                                    Rule::Unique(*d, *e),
                                    context.clone(),
                                );
                                entry.insert(id);
                                state.member_order.push(v);
                                forced = true;
                            }
                        }
                        if forced {
                            break 'pairs;
                        }
                    } else if best
                        .as_ref()
                        .is_none_or(|choice| live.len() < choice.live.len())
                    {
                        best = Some(Choice { sum, live, context });
                    }
                }
            }
            for (&v, &ban) in &state.banned {
                if let Some(&member) = state.members.get(&v) {
                    return Ok(Closure::Conflict(self.arena.add(
                        scope,
                        Fact::False,
                        Rule::Conflict,
                        vec![ban, member],
                    )));
                }
            }
            if before == (state.members.len(), state.banned.len()) {
                return Ok(Closure::Quiet(best));
            }
        }
    }

    fn dfs(&mut self, mut state: State, scope: usize) -> Result<Option<Id>, ()> {
        self.tick()?;
        if self.nodes >= self.node_limit {
            return Err(());
        }
        self.nodes += 1;
        let choice = match self.close(&mut state, scope)? {
            Closure::Conflict(id) => return Ok(Some(id)),
            Closure::Quiet(None) => return Ok(None),
            Closure::Quiet(Some(choice)) => choice,
        };
        let mut scopes = vec![];
        let context_len = choice.context.len();
        let mut premises = choice.context;
        for (d, e) in choice.live {
            let assumptions = vec![Fact::Member(d), Fact::Member(e)];
            let child = self.arena.enter(scope, assumptions.clone());
            let mut next = state.clone();
            for (v, fact) in [d, e].into_iter().zip(assumptions) {
                let id = self.arena.add(child, fact, Rule::Assumption, vec![]);
                if let std::collections::btree_map::Entry::Vacant(entry) = next.members.entry(v) {
                    entry.insert(id);
                    next.member_order.push(v);
                }
            }
            let Some(conflict) = self.dfs(next, child)? else {
                return Ok(None);
            };
            scopes.push(child);
            premises.push(conflict);
        }
        Ok(Some(self.arena.add(
            scope,
            Fact::False,
            Rule::Join {
                cover: Cover::Factor(choice.sum),
                scopes,
                context: context_len,
            },
            premises,
        )))
    }
}

pub(super) fn run(
    n: usize,
    work: usize,
    nodes: usize,
    limits: &Limits,
) -> (Option<Certificate>, Stats) {
    assert!((3..=1_000_000).contains(&n));
    let started = Instant::now();
    let mut filter = Filter {
        n,
        left: work,
        node_limit: nodes,
        nodes: 0,
        limits,
        arena: Arena::new(),
        primes: HashMap::new(),
        factors: HashMap::new(),
    };
    let mut state = State::default();
    for v in [1, 2, n] {
        let id = filter.arena.add(0, Fact::Member(v), Rule::Initial, vec![]);
        state.members.insert(v, id);
        state.member_order.push(v);
    }
    let proof = filter
        .dfs(state, 0)
        .ok()
        .flatten()
        .map(|id| filter.arena.certificate(n, id));
    let stats = Stats {
        seconds: started.elapsed().as_secs_f64(),
        work: work - filter.left,
        nodes: filter.nodes,
        refuted: proof.is_some(),
    };
    (proof, stats)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, atomic::AtomicBool};

    #[test]
    fn cached_arithmetic_matches_independent_trial_division() {
        let limits = Limits {
            deadline: None,
            cancel: Arc::new(AtomicBool::new(false)),
            interrupted: Arc::new(AtomicBool::new(false)),
        };
        for n in [3, 113, 512, 1_000_000] {
            let mut f = Filter {
                n,
                left: 10_000_000,
                node_limit: 0,
                nodes: 0,
                limits: &limits,
                arena: Arena::new(),
                primes: HashMap::new(),
                factors: HashMap::new(),
            };
            let mut sums = (2..=(2 * n).min(2048)).collect::<Vec<_>>();
            sums.extend([n, n + 1, n + 2, 2 * n - 1, 2 * n]);
            for sum in sums {
                let expected = (1..=sum.isqrt())
                    .filter(|&d| sum.is_multiple_of(d) && sum / d <= n)
                    .map(|d| (d, sum / d))
                    .collect::<Vec<_>>();
                assert_eq!(f.domain(sum).unwrap(), expected);
                assert_eq!(f.domain(sum).unwrap(), expected);
                let prime = (2..=sum.isqrt()).all(|d| !sum.is_multiple_of(d));
                assert_eq!(f.prime(sum).unwrap(), prime);
            }
        }
    }
}
