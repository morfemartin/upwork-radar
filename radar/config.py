"""Load and validate the YAML config directory.

A config directory holds:
  lanes.yaml      lane dictionaries (terms, negatives, critical missing skills, concept flags)
  countries.yaml  country tiers and banned list
  weights.yaml    factor weights, logistic bias, thresholds, buckets
  profiles.yaml   sending identities, people and routing rules
  portfolio.yaml  real portfolio pieces (the only source analogs can come from)
  searches.yaml   searches the fetch agent runs (not used by the scorer itself)
  rules.yaml      proposal lint rules (word limits, banned phrases)

Optional (v2, every feature off when absent):
  features.yaml   feature flags; drafting and sending are hard-locked off
  policy.yaml     pass/review/reject policy per lane, versioned
  track_record.yaml  (optional) projects we delivered: affinity with similar jobs and clients
  context dir     knowledge/profiles/*.yaml: the four-dimension professional model
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class LaneConfig(BaseModel):
    label: str
    priority: float = Field(ge=0, le=1)
    terms: dict[str, float]
    negative: dict[str, float] = Field(default_factory=dict)
    critical_missing: list[str] = Field(default_factory=list)
    minor_missing: list[str] = Field(default_factory=list)   # tools we don't use: penalty, not knockout
    min_budget: float = 0.0              # fixed budgets under half of this are knocked out
    exploratory: bool = False            # strategic-expansion lane: never passes, review only


class LanesConfig(BaseModel):
    saturation: float = 8.0              # sum of term weights that maps to strength 1.0
    min_strength: float = 0.25           # below this a lane does not count
    title_multiplier: float = 2.0
    lanes: dict[str, LaneConfig]
    negative_global: dict[str, float] = Field(default_factory=dict)
    physical_presence: list[str] = Field(default_factory=list)
    language_required: list[str] = Field(default_factory=list)  # languages we cannot work in
    flags: dict[str, list[str]] = Field(default_factory=dict)   # H1..H5
    full_mode_terms: list[str] = Field(default_factory=list)
    deferred_start: list[str] = Field(default_factory=list)  # 'just collecting quotes' signals
    roles: "RolesConfig" = Field(default_factory=lambda: RolesConfig())
    # main deliverable -> lane. The deliverable the title asks for (earliest in the title) decides the
    # primary lane over topic words: "Clothing Brand Logo" is a logo (branding), not a tech pack.
    deliverables: dict[str, str] = Field(default_factory=dict)
    # deliverables that are a SERVICE applied to an object ("embroidery digitizing" of a logo): when the
    # title names one, it is what is bought, whatever object follows
    services: list[str] = Field(default_factory=list)


class RolesConfig(BaseModel):
    """Title-level role check. Lane terms say *what* a job is about ("landing pages"); the role in the
    title says *who* the client is hiring ("Copywriter"). A title that names only roles we do not
    perform is out of our capabilities even when its topic matches a lane."""
    off_target: list[str] = Field(default_factory=list)   # roles we do not perform
    ours: list[str] = Field(default_factory=list)         # roles we perform; any of them keeps the job


class CountriesConfig(BaseModel):
    """Client country. ``tiers`` (0-3) is the v1 scale; ``values`` (0-1 per group of countries) replaces it
    where given, so the team can rank purchasing power finely. ``restricted`` countries only go on when
    the job is exceptional (see score.restricted_country)."""
    tiers: dict[int, list[str]] = Field(default_factory=dict)
    banned: list[str] = Field(default_factory=list)
    aliases: dict[str, str] = Field(default_factory=dict)
    values: dict[float, list[str]] = Field(default_factory=dict)
    default_value: float | None = None   # unlisted or unknown country when ``values`` is used
    restricted: list[str] = Field(default_factory=list)
    restricted_min_score: float = 75.0   # with exceptional fit, a restricted country goes to review

    def normalize(self, country: str | None) -> str | None:
        if not country:
            return None
        return self.aliases.get(country, country)

    def tier(self, country: str | None) -> int:
        c = self.normalize(country)
        for t, names in self.tiers.items():
            if c in names:
                return int(t)
        return 0

    def is_banned(self, country: str | None) -> bool:
        return self.normalize(country) in self.banned

    def is_restricted(self, country: str | None) -> bool:
        return self.normalize(country) in self.restricted

    def value(self, country: str | None) -> float:
        """0-1 purchasing-power value of the client's country."""
        if not self.values:
            return self.tier(country) / 3
        c = self.normalize(country)
        for v, names in self.values.items():
            if c is not None and c in names:
                return float(v)
        return self.default_value if self.default_value is not None else 0.0


class Bucket(BaseModel):
    max: float | None                    # upper bound (exclusive); None = open
    value: float


class UpsideConfig(BaseModel):
    """Earning potential beyond the posted budget: a $20/h or $500 job from a client who keeps hiring
    can be worth far more. Multiplies the expected pay (capped)."""
    terms: list[str] = Field(default_factory=list)        # 'ongoing', 'long-term', 'retainer', ...
    terms_multiplier: float = 1.5
    long_durations: list[str] = Field(default_factory=list)   # duration labels that signal a long engagement
    long_multiplier: float = 1.5                          # fixed-price jobs only (hourly already counts hours)
    big_spender_usd: float = 10000.0
    big_spender_multiplier: float = 1.3
    cap: float = 3.0


class EngagementConfig(BaseModel):
    """Who the client is already talking to, and where it wants its freelancer. Every value lowers the
    score (and with it P(hire) and the expected value); none rejects a job, except a location the client
    requires that none of our senders is in. Absent from weights.yaml = 2.1.0 behaviour."""
    interview_points: float = 0.0        # points off per freelancer the client already interviews
    interview_max_points: float = 0.0    # cap on those points
    invite_points: float = 0.0           # points off per invite a freelancer answered
    invite_max_points: float = 0.0       # cap on those points
    unknown_answer_rate: float = 0.5     # share of invites taken as answered when Upwork hides the unanswered count
    home_countries: list[str] = Field(default_factory=list)  # where our senders are
    preferred_elsewhere_points: float = 0.0  # points off when the client prefers other countries (not required)


class WeightsConfig(BaseModel):
    weights: dict[str, float]
    bias: float = -3.0                   # logistic intercept
    slope: float = 5.0                   # logistic slope on the 0-1 weighted mean
    notify_threshold: float = 60.0       # 0-100 score needed to reach Slack
    max_age_hours: float = 72.0
    crowded_proposals: int = 50
    crowded_min_fit: float = 0.85
    competition_buckets: list[Bucket]
    duration_hours: dict[str, float]
    pay_reference: float = 3000.0        # USD that maps pay_size to 1.0
    connect_value_usd: float = 0.15
    full_mode_min_chars: int = 1200
    require_details: bool = True         # a job needs its `get` (client record) to pass
    shortlist_limit: int = 15            # max `get` calls per run
    max_briefs: int = 5                  # max proposals drafted (and notified) per run, best first
    max_review_alerts: int = 3           # max "para revisión" items per run (policy verdicts only)
    max_review_per_day: int = 12         # max review items per UTC day, counted from the alert ledger
    review_digest_min: int = 2           # from this many review items in one run: one digest message
    shortlist_margin: float = 15.0       # points below threshold still worth a `get`
    country_weight: float = 0.35         # share of the client factor that is the country
    new_client_penalty: float = 0.0      # points off for a client with no history (never a knockout)
    rank_by: str = "score"               # "score" or "expected_value" (P(hire) x pay - Connects)
    upside: UpsideConfig | None = None
    engagement: EngagementConfig | None = None


class Identity(BaseModel):
    id: str
    label: str
    sender: str                          # person key in `people`
    via: str                             # "freelancer" | "agency"
    preference: int                      # 1 = most preferred
    lane_strength: dict[str, float]      # 0-1 credibility per lane (reviews + portfolio)
    default_strength: float = 0.3


class Person(BaseModel):
    name: str
    slack_id: str = ""


class RoutingConfig(BaseModel):
    """Two objectives when choosing the sending identity (needs the professional model):
    win now (probability of hire) and grow each member's own Upwork history where they are competitive.
    All zero = choose the most likely identity only (v1 behaviour)."""
    agency_lift: float = 0.0             # share of the agency's collective credibility an agency identity carries
    growth_weight: float = 0.0           # utility bonus for an identity whose holder is building history
    max_sacrifice: float = 0.0           # max relative drop in probability accepted for growth (0.1 = 10%)
    growth_target_contracts: int = 3     # contracts in a lane after which a member no longer "builds history"


class ProfilesConfig(BaseModel):
    identities: list[Identity]
    people: dict[str, Person]
    lane_assignee: dict[str, str] = Field(default_factory=dict)  # lane -> person
    default_assignee: str
    identity_floor: float = 0.6          # score multiplier floor: floor + (1-floor) * strength
    holder_routing: bool = False         # a personal (freelancer) identity is always tagged to its sender
    routing: RoutingConfig = Field(default_factory=RoutingConfig)


class PortfolioItem(BaseModel):
    id: str
    name: str
    lanes: list[str]
    tags: list[str]
    problem: str
    phrase_en: str
    uploaded: bool = True
    identities: list[str] = Field(default_factory=list)  # empty = any identity may cite it


class TrackItem(BaseModel):
    """A project we actually delivered (or a client who interviewed us): a job that looks like it, or a
    client that looks like theirs, is likelier to hire us."""
    id: str
    lanes: list[str]
    tags: list[str] = Field(default_factory=list)
    industry: list[str] = Field(default_factory=list)   # terms that name the client's industry
    country: str | None = None
    outcome: str = "won"                                # won | rehired | interview
    identities: list[str] = Field(default_factory=list)


class TrackRecordConfig(BaseModel):
    items: list[TrackItem] = Field(default_factory=list)
    outcome_factor: dict[str, float] = Field(default_factory=lambda: {"rehired": 1.0, "won": 0.95,
                                                                       "interview": 0.8})
    industry_bonus: float = 0.15
    country_bonus: float = 0.05


class PortfolioConfig(BaseModel):
    items: list[PortfolioItem]
    not_uploaded_factor: float = 0.75

    def get(self, item_id: str) -> PortfolioItem | None:
        return next((i for i in self.items if i.id == item_id), None)


class RulesConfig(BaseModel):
    fast_words: tuple[int, int] = (80, 180)
    full_words: tuple[int, int] = (400, 700)
    banned_phrases: list[str] = Field(default_factory=list)
    name_tokens: list[str] = Field(default_factory=list)   # must not appear in first sentence
    hook_types: list[str] = Field(default_factory=lambda: ["A", "B", "C", "D", "E"])


LOCKED_OFF = ("auto_draft", "auto_send")


class FeaturesConfig(BaseModel):
    """Every new behaviour ships dark. Flags only switch on through a reviewed PR."""
    policy_verdicts: bool = False        # pass/review/reject/unknown with reasons
    capability_scoring: bool = False     # four-dimension professional model in score and routing
    client_risk: bool = False            # Client Risk Index as a factor and policy input
    commercial_potential: bool = False   # value beyond budget: repeat, expansion, strategic lane
    exploratory_lanes: bool = False      # strategic-expansion lanes reach review (never pass)
    team_combos: bool = False            # suggest member combinations for multi-lane jobs
    dynamic_frequency: bool = False      # adapt search cadence to observed yield
    slack_bot: bool = False              # chat.update + reactions; webhook stays as fallback
    slack_detail: bool = False           # briefs carry the full posting in Spanish + an analysis, posted to Slack
    auto_draft: bool = False             # LOCKED: proposal drafting by agents
    auto_send: bool = False              # LOCKED: proposal submission
    context_dir: str | None = None       # where profile contexts live (relative to config dir)
    proposals_dir: str | None = None     # archive of proposals we sent (references + learning)

    def model_post_init(self, __context) -> None:
        for name in LOCKED_OFF:
            if getattr(self, name):
                raise ValueError(f"feature {name} is locked off until the team approves it")


class LanePolicy(BaseModel):
    """Commercial protection per lane. Floors protect; they do not rank."""
    min_fixed: float | None = None       # under this: reject
    review_fixed: float | None = None    # between min and this: review
    min_rate: float | None = None        # hourly max under this: reject
    review_rate: float | None = None
    max_proposals: int | None = None     # above: reject unless capability fit is exceptional
    review_proposals: int | None = None
    disabled: bool | None = None         # lane switched off by a strategy overlay: reject
    monthly_cap: int | None = None       # max alerts per month in this lane (strategy overlay)
    min_fit: float | None = None         # capability fit under this: review (positioning fit required)


class PolicyConfig(BaseModel):
    version: str = "0"
    default: LanePolicy = Field(default_factory=LanePolicy)
    lanes: dict[str, LanePolicy] = Field(default_factory=dict)
    client_min_rating: float = 3.5       # with >= client_min_reviews reviews: reject
    client_review_rating: float = 4.5
    client_min_reviews: int = 1
    max_risk: float = 0.7                # Client Risk Index above this: reject
    review_risk: float = 0.45
    exceptional_fit: float = 0.9         # capability fit that overrides crowding

    # person -> lane -> overrides: a profile's own commercial policy (applies to jobs assigned to them)
    profiles: dict[str, dict[str, LanePolicy]] = Field(default_factory=dict)

    def for_lane(self, lane: str | None, person: str | None = None) -> LanePolicy:
        base = self.default.model_dump()
        if lane and lane in self.lanes:
            base.update({k: v for k, v in self.lanes[lane].model_dump().items() if v is not None})
        own = self.person_lane(lane, person)
        if own is not None:
            base.update({k: v for k, v in own.model_dump().items() if v is not None})
        return LanePolicy(**base)

    def person_lane(self, lane: str | None, person: str | None) -> LanePolicy | None:
        return (self.profiles.get(person) or {}).get(lane) if (lane and person) else None


class Config(BaseModel):
    lanes: LanesConfig
    countries: CountriesConfig
    weights: WeightsConfig
    profiles: ProfilesConfig
    portfolio: PortfolioConfig
    rules: RulesConfig
    searches: dict = Field(default_factory=dict)
    features: FeaturesConfig = Field(default_factory=FeaturesConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    track_record: TrackRecordConfig = Field(default_factory=TrackRecordConfig)
    root: Path | None = None


def _load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_config(root: str | Path) -> Config:
    root = Path(root)
    required = ["lanes", "countries", "weights", "profiles", "portfolio", "rules"]
    missing = [n for n in required if not (root / f"{n}.yaml").exists()]
    if missing:
        raise FileNotFoundError(f"config dir {root} is missing: {', '.join(m + '.yaml' for m in missing)}")
    data = {n: _load(root / f"{n}.yaml") for n in required}
    optional = {n: _load(root / f"{n}.yaml") for n in ("searches", "features", "policy", "track_record")
                if (root / f"{n}.yaml").exists()}
    cfg = Config(**data, **optional, root=root)
    _apply_strategies(cfg, root / "strategy")
    exp = root / "lanes.exploratory.yaml"
    if cfg.features.exploratory_lanes and exp.exists():
        # strategic-expansion lanes only exist for the classifier when the flag is on,
        # so adding them to the repo cannot change today's decisions
        for name, lane in (_load(exp).get("lanes") or {}).items():
            if name in cfg.lanes.lanes:
                raise ValueError(f"exploratory lane {name} already defined in lanes.yaml")
            cfg.lanes.lanes[name] = LaneConfig(**lane, exploratory=True) if "exploratory" not in lane \
                else LaneConfig(**lane)
    _cross_check(cfg)
    return cfg


def _apply_strategies(cfg: Config, folder: Path) -> None:
    """``strategy/<lane>.yaml`` holds named options for an open commercial decision and the one
    that is ``active``. The active option overrides that lane's policy, so switching strategy is a
    one-line change and never touches lanes.yaml (legacy scoring is unaffected)."""
    if not folder.is_dir():
        return
    for f in sorted(folder.glob("*.yaml")):
        data = _load(f)
        active = data.get("active")
        opt = (data.get("options") or {}).get(active)
        if opt is None:
            raise ValueError(f"{f.name}: active option {active!r} not in options")
        fields = {k: v for k, v in opt.items() if k in LanePolicy.model_fields}
        merged = {**(cfg.policy.lanes[f.stem].model_dump() if f.stem in cfg.policy.lanes else {}), **fields}
        cfg.policy.lanes[f.stem] = LanePolicy(**merged)


def _cross_check(cfg: Config) -> None:
    lanes = set(cfg.lanes.lanes)
    for item in cfg.portfolio.items:
        bad = set(item.lanes) - lanes
        if bad:
            raise ValueError(f"portfolio item {item.id} uses unknown lanes {sorted(bad)}")
    for ident in cfg.profiles.identities:
        bad = set(ident.lane_strength) - lanes
        if bad:
            raise ValueError(f"identity {ident.id} uses unknown lanes {sorted(bad)}")
        if ident.sender not in cfg.profiles.people:
            raise ValueError(f"identity {ident.id} sender {ident.sender!r} not in people")
    for lane, person in cfg.profiles.lane_assignee.items():
        if lane not in lanes or person not in cfg.profiles.people:
            raise ValueError(f"lane_assignee {lane}->{person} references unknown lane or person")
    for person, lanes_ in cfg.policy.profiles.items():
        if person not in cfg.profiles.people:
            raise ValueError(f"policy profile {person!r} not in people")
    for term, lane in cfg.lanes.deliverables.items():
        if lane not in lanes and not (cfg.root and (Path(cfg.root) / "lanes.exploratory.yaml").exists()):
            raise ValueError(f"deliverable {term!r} -> unknown lane {lane!r}")
    if cfg.profiles.default_assignee not in cfg.profiles.people:
        raise ValueError("default_assignee not in people")
    for t in cfg.track_record.items:
        bad = set(t.lanes) - lanes
        if bad:
            raise ValueError(f"track_record item {t.id} uses unknown lanes {sorted(bad)}")
    ids = [i.id for i in cfg.portfolio.items]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate portfolio ids")
