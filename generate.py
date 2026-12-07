#!/usr/bin/env python3
"""
Mindforge - Daily YouTube Shorts content generator
===================================================
Generates one 60-second psychology video package per day:
  - Video idea + hook
  - Title (3 options)
  - Hashtags / tags
  - YouTube description
  - 5-scene silent stickman visual script with exact text overlays for CapCut

Output:  content/YYYY-MM-DD.md  +  content/YYYY-MM-DD.json
State:   content/state.json   (used topics + per-date topic map, so nothing repeats)
Data:    content/hook_bank.json   (categorised hooks + usage + perf slots)
         content/content_map.json (permanent topic status: proven/made/remix/skipped)
Prompts: prompts/*.md             (optional external prompt templates)

Runs with ZERO external dependencies (Python 3.8+ stdlib only), so it works
flawlessly in GitHub Actions with no pip install step. Every data file is
optional: if one is missing or corrupt, the built-in defaults are used and the
daily run still succeeds.

Optional: set OPENAI_API_KEY to have an LLM write the copy instead of the
built-in template engine. Falls back to the local engine automatically.
"""

import hashlib
import json
import os
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
CONTENT_DIR = ROOT / "content"
CONTENT_DIR.mkdir(exist_ok=True)
STATE_FILE = CONTENT_DIR / "state.json"
HOOK_BANK_FILE = CONTENT_DIR / "hook_bank.json"
CONTENT_MAP_FILE = CONTENT_DIR / "content_map.json"
PROMPTS_DIR = ROOT / "prompts"

# Phase 2: optional research interface. generate.py only ever READS this file;
# research.py owns all writes. Missing/stale/corrupt data simply falls back to
# the deterministic Phase 1 selection below.
RESEARCH_LATEST_FILE = CONTENT_DIR / "research" / "latest.json"
RESEARCH_SCHEMA_VERSION = 1
RESEARCH_MAX_AGE_DAYS = 3
RESEARCH_ENV_VAR = "MF_RESEARCH"

# ---------------------------------------------------------------------------
# Content bank: 48 evergreen psychology concepts.
# Each entry feeds the 5-scene template engine. 48 topics x multiple title/hook
# variants = several years of non-repeating daily content.
# ---------------------------------------------------------------------------
BANK = [
    {
        "topic": "Dopamine Detox",
        "misconception": "Dopamine is the pleasure chemical.",
        "truth": "Dopamine is about WANTING, not liking. Your brain fires it before the reward, chasing it.",
        "mechanism": "Every scroll, ping and like is a cue tied to a possible reward. Nothing satisfies — so you scroll again. The loop, not the pleasure, is the product.",
        "evidence": "Research on reward prediction errors suggests reward cues can keep you checking even when the payoff feels flat. The exact size of the effect varies by person and context.",
        "action": "Delay your first phone check by 30 minutes tomorrow. Notice the itch. That's the loop."
    },
    {
        "topic": "Negativity Bias",
        "misconception": "Bad days mean a bad life.",
        "truth": "Your brain tends to weight negative events more heavily than positive ones. It's a survival feature.",
        "mechanism": "Ancestors who ignored a rustling bush died. You inherited a brain that treats a rude email like a predator.",
        "evidence": "Baumeister's classic 'Bad is stronger than good' review (2001) found negative information is processed more thoroughly across many domains.",
        "action": "Write down 3 things that went right tonight. It's not cringe — it's counterweight."
    },
    {
        "topic": "Spotlight Effect",
        "misconception": "Everyone noticed you tripped.",
        "truth": "Nobody is watching you. They're busy worrying that YOU'RE watching THEM.",
        "mechanism": "Your brain treats your perspective as the center of the world. It forgets everyone else has their own spotlight.",
        "evidence": "Gilovich et al. (2000): students wearing an embarrassing t-shirt guessed 46% of the room noticed. Actual number: ~23%.",
        "action": "Next time you feel judged, ask: 'What was I thinking about THAT stranger yesterday?' Exactly."
    },
    {
        "topic": "Implementation Intentions",
        "misconception": "You need more willpower.",
        "truth": "You don't need motivation. You need a pre-decided IF-THEN plan.",
        "mechanism": "'If X happens, I will do Y' moves the choice from the moment of weakness to right now, when you're strong.",
        "evidence": "Gollwitzer & Sheeran's meta-analysis of 94 studies: if-then plans had a medium-to-large effect on goal achievement.",
        "action": "Replace 'I'll exercise more' with 'If it's 7am, I put on my shoes.' That's the whole trick."
    },
    {
        "topic": "The Zeigarnik Effect",
        "misconception": "Unfinished tasks fade away.",
        "truth": "Your brain keeps unfinished tasks open like 40 browser tabs — on purpose.",
        "mechanism": "Open loops create cognitive tension. That's why cliffhangers work and why you can't relax with a messy to-do list.",
        "evidence": "Early observations of waiters suggested they remembered unpaid orders and forgot them once the bill was paid (Zeigarnik, 1927). Later work focuses on the tension of unfinished goals.",
        "action": "Can't focus? Write the unfinished task on paper. The loop closes. Your RAM frees up."
    },
    {
        "topic": "Emotional Granularity",
        "misconception": "You're just 'stressed'.",
        "truth": "People who name emotions precisely (not 'bad' — 'resentful') regulate them dramatically better.",
        "mechanism": "A vague emotion feels like weather. A precise label becomes a problem you can solve. Language IS regulation.",
        "evidence": "A 2017 Emotion journal study found higher emotional granularity predicted lower escalation into depression after stressful events.",
        "action": "Right now, name this week's feeling in one specific word. Not 'bad'. Go."
    },
    {
        "topic": "Hedonic Adaptation",
        "misconception": "The new phone will make you happy.",
        "truth": "Every upgrade becomes your boring baseline within weeks. Your brain resets happiness to neutral.",
        "mechanism": "Evolution can't let you stay satisfied — satisfaction stops the striving that kept ancestors alive. You're built to adapt.",
        "evidence": "Brickman's 1978 study found lottery winners and people with spinal injuries tended to return toward baseline happiness; later research shows the pattern is imperfect.",
        "action": "Want more joy? Don't add. Pause and subtract familiarity: skip your favorite thing for 2 weeks."
    },
    {
        "topic": "The Mere Exposure Effect",
        "misconception": "You like what's good.",
        "truth": "You like what's FAMILIAR. Familiarity itself gets mistaken for goodness.",
        "mechanism": "Your brain reads easy-processing as safe, and safe as good. Repetition literally manufactures liking.",
        "evidence": "Zajonc (1968): repeating random shapes and nonsense words to people made them rate the meaningless items more positively.",
        "action": "Advertisers know this. Ask yourself: do I love this brand, or have I just seen it 400 times?"
    },
    {
        "topic": "Decision Fatigue",
        "misconception": "You're lazy after 3pm.",
        "truth": "Some studies suggest decisions can drain mental energy; by evening, you may default to whatever's easiest.",
        "mechanism": "A widely cited 2011 study found judges' parole rulings dropped before breaks — but later analyses argue case order explains much of the pattern. Treat the effect as contested.",
        "evidence": "Danziger et al. (2011), PNAS, reported favorable rulings peaked at session start and fell before food breaks; the finding remains debated.",
        "action": "Decide tonight: clothes, breakfast, first task. Save your 3pm brain from your 9am brain."
    },
    {
        "topic": "Social Contagion",
        "misconception": "Your mood is only yours.",
        "truth": "Emotions spread through your network like a virus — up to 3 people away from you.",
        "mechanism": "Mood, tone and posture can spread through social contact. The mirror-system story is one proposed mechanism, not a settled one.",
        "evidence": "Framingham Heart Study data (Fowler & Christakis, 2008) found happiness clustered within three degrees of social connection; causal claims are contested.",
        "action": "You can't control everything you feel. But you control who you stand next to. Choose carefully."
    },
    {
        "topic": "Loss Aversion",
        "misconception": "You choose logically.",
        "truth": "Losing $100 hurts about twice as much as gaining $100 feels good.",
        "mechanism": "Your ancestors couldn't afford a bad bet. Modern result: you stay in bad jobs, bad relationships, bad stocks — because leaving feels like loss.",
        "evidence": "Kahneman & Tversky's prospect theory (1979) — the research that eventually won a Nobel Prize.",
        "action": "Stuck on a decision? Ask: 'If I were already out of this, would I choose back in?' That's your answer."
    },
    {
        "topic": "The Peak-End Rule",
        "misconception": "Your memory records experiences accurately.",
        "truth": "You only remember 2 things: the emotional peak, and how it ended.",
        "mechanism": "Your brain compresses hours into snapshots. A fine vacation with a bad ending gets stored as a bad vacation.",
        "evidence": "Kahneman's cold water experiment: people chose to repeat a LONGER unpleasant experience if it ended slightly warmer.",
        "action": "Design your endings. Last 5 minutes of a date, a meeting, a day — that's the whole memory."
    },
    {
        "topic": "Cognitive Dissonance",
        "misconception": "You change your behavior to match your beliefs.",
        "truth": "It's usually the reverse: you change your beliefs to match your behavior.",
        "mechanism": "Holding two conflicting ideas is physically uncomfortable. The cheapest fix is rewriting what you believe.",
        "evidence": "Festinger & Carlsmith (1959): paid $1 to lie that a boring task was fun, subjects actually started believing it. Paid $20? Didn't.",
        "action": "Notice when you justify. That discomfort you're smoothing over? That's the signal worth listening to."
    },
    {
        "topic": "Parasympathetic Breathing",
        "misconception": "Calm comes from the mind.",
        "truth": "You can hack anxiety directly through the body. Exhale longer than you inhale.",
        "mechanism": "Long exhales activate the vagus nerve, which tells your heart to slow down. Mind follows body — not just the other way.",
        "evidence": "A 2017 review in Frontiers in Psychology reported that slow-breathing practices can increase relaxation markers; effects on cortisol are less consistent.",
        "action": "Inhale 4 seconds. Exhale 8. Do it 5 times. That's a nervous system reset, no app required."
    },
    {
        "topic": "The Dunning-Kruger Effect",
        "misconception": "Confident people are competent.",
        "truth": "Beginners often feel MOST confident — because they don't know enough to see their own gaps.",
        "mechanism": "The skills needed to be good at something are the same skills needed to judge if you're good at it. Beginners can't judge.",
        "evidence": "Kruger & Dunning (1999): lowest-quartile test takers estimated their rank near the 60th percentile. Actual: ~12th.",
        "action": "Feeling like an impostor? That's usually what growth feels like. The confident beginner is the one to worry about."
    },
    {
        "topic": "Habit Stacking",
        "misconception": "New habits need new time slots.",
        "truth": "The easiest habit to build attaches to one you already have.",
        "mechanism": "Existing habits are established neural highways. Piggybacking skips the hardest part: remembering.",
        "evidence": "Habit research and clinical practice suggest anchoring a new behavior to an existing routine can make it easier to remember (Fogg's Tiny Habits framework). The size of the advantage varies.",
        "action": "Formula: 'After I [existing habit], I will [tiny new habit].' After coffee, one pushup. That's it."
    },
    {
        "topic": "Ego Depletion Myth",
        "misconception": "Willpower is a muscle that runs out.",
        "truth": "It's more like a mindset. People who believe willpower is abundant may perform better late in the day.",
        "mechanism": "Your beliefs about fatigue can shape your limits, though the effect is not universal.",
        "evidence": "Job, Dweck & Walton (2010) found that people who believed willpower was abundant showed less of a performance drop; the effect is not universal.",
        "action": "That 'I'm too tired to start' voice at 8pm? Test it. Start for 2 minutes. Watch the tank refill."
    },
    {
        "topic": "The Takeaway Effect",
        "misconception": "Scarcity tricks are only for sales.",
        "truth": "Your brain values anything about to be taken away — including people, roles, and identities.",
        "mechanism": "Loss looms larger than gain. Psychological reactance kicks in when freedom shrinks: 'I want it MORE now that I can't have it.'",
        "evidence": "Worchel's cookie jar study (1975): cookies in a nearly empty jar were rated tastier than identical cookies in a full one.",
        "action": "Notice the pull when something becomes scarce — a job offer deadline, a distant ex. Is it real value, or just loss?"
    },
    {
        "topic": "Sleep & Memory Consolidation",
        "misconception": "Sleep is downtime.",
        "truth": "While you sleep, your brain replays the day at high speed and files what matters.",
        "mechanism": "During deep sleep, the hippocampus re-broadcasts the day's memories to the cortex for long-term storage. All-nighters delete the work you did.",
        "evidence": "Decades of sleep research show that sleeping after learning improves recall compared with staying awake, though the size of the benefit varies.",
        "action": "Studying for something important? Review it right before bed. Sleep is your study session's second half."
    },
    {
        "topic": "Anchoring",
        "misconception": "You estimate prices and numbers independently.",
        "truth": "The first number you see drags every later judgment toward it — even random ones.",
        "mechanism": "Your brain adjusts away from the anchor, but never adjusts far enough. Every negotiator knows this.",
        "evidence": "Tversky & Kahneman (1974): after a rigged wheel stopped at 10 or 65, median estimates of the percentage of African nations in the UN were about 25% and 45%.",
        "action": "Before any negotiation, set YOUR anchor first — even in your head. Never let them place the first number."
    },
    {
        "topic": "The Progress Principle",
        "misconception": "Motivation comes from purpose.",
        "truth": "The single biggest motivator is small, visible PROGRESS in meaningful work.",
        "mechanism": "Progress triggers a positive feedback loop: progress → better mood → better work → more progress. Tiny wins compound.",
        "evidence": "Amabile & Kramer analyzed ~12,000 workday diary entries: 'making progress' topped the inner-work-life motivators, far above recognition.",
        "action": "End each workday by writing one line of visible progress. Momentum is a file you maintain."
    },
    {
        "topic": "Egocentric Bias",
        "misconception": "You remember your contributions accurately.",
        "truth": "You systematically overestimate how much YOU did — in every group, every project, every household.",
        "mechanism": "Your own effort is fully visible to you. Everyone else's work is invisible unless you look. So your ledger inflates.",
        "evidence": "Ross & Sicoly (1979), Journal of Personality and Social Psychology: spouses' estimates of their own share of household work summed to more than 100%.",
        "action": "Before you say 'I did everything', assume your mental ledger is inflated. It is. Thank someone specific today."
    },
    {
        "topic": "The Paradox of Choice",
        "misconception": "More options = more freedom = more happiness.",
        "truth": "A moderate number of options can help; beyond that, more choice can increase paralysis and regret — especially when options are hard to compare.",
        "mechanism": "Every option carries imagined trade-offs. Rejecting options can feel like a loss, even when the choice is good.",
        "evidence": "Iyengar & Lepper's jam study (2000): 24 jam options drew more browsers; in that study, 6 options sold about 10x more.",
        "action": "For big decisions, cut the menu to 3. 'Good enough' beats 'best' when 'best' is unknowable."
    },
    {
        "topic": "Post-Traumatic Growth",
        "misconception": "Trauma only destroys.",
        "truth": "Many trauma survivors report at least one domain of positive growth afterward.",
        "mechanism": "Suffering shatters assumptions. Rebuilding them — deliberately — can produce deeper relationships, new priorities, and real strength.",
        "evidence": "Tedeschi & Calhoun's research suggests roughly half to two-thirds of trauma survivors report growth in at least one of five life domains; growth often coexists with distress.",
        "action": "Not every wound is a gift — but the question 'who am I becoming because of this?' is worth asking. Ask it."
    },
    {
        "topic": "Temptation Bundling",
        "misconception": "You must separate work from fun.",
        "truth": "Pair a 'should' with a 'want' and the 'should' inherits the pull.",
        "mechanism": "Instant gratification is the strongest force in habit design. Bundle it with delayed payoffs and both fire at once.",
        "evidence": "Milkman's gym study (2014): making tempting audiobooks available only at the gym increased gym visits by about 51% in that sample.",
        "action": "Only listen to your favorite podcast while walking. Only that show while doing chores. Design the bundle."
    },
    {
        "topic": "Illusion of Transparency",
        "misconception": "People can tell you're nervous.",
        "truth": "Your inner state is far less visible than you think. Nobody can hear your thoughts.",
        "mechanism": "You experience your feelings at full volume from the inside. Observers only get a tiny, easily-masked external signal.",
        "evidence": "Gilovich (1998): speakers rated their nervousness 6.5/10; audience estimates averaged ~5.25 — and predicted quality just fine.",
        "action": "That shaking-hands feeling before you present? They can't see it. Walk in like it's true — because it is."
    },
    {
        "topic": "Fundamental Attribution Error",
        "misconception": "People who cut you off are jerks.",
        "truth": "You judge others by their actions but yourself by your circumstances.",
        "mechanism": "When others fail, you see character. When you fail, you see context. The same brain, the same event, opposite explanations.",
        "evidence": "Ross (1977) named the bias; dozens of studies confirm we overweight disposition and underweight situation for others' behavior.",
        "action": "Next time someone's 'being difficult', generate 2 situational explanations first. Then respond to the more human one."
    },
    {
        "topic": "Cognitive Reappraisal",
        "misconception": "You feel what you feel — period.",
        "truth": "Between event and emotion sits interpretation. Change the interpretation, change the emotion.",
        "mechanism": "The same arousal reads as excitement or anxiety depending on the story you attach. The body doesn't choose the label — you do.",
        "evidence": "Brooks (2014): people who relabeled anxiety as 'excitement' before public speaking outperformed those told to 'calm down'.",
        "action": "Racing heart before something big? Say: 'This is energy.' Your body believes you."
    },
    {
        "topic": "The Fresh Start Effect",
        "misconception": "New habits should start... whenever.",
        "truth": "Temporal landmarks — Mondays, birthdays, New Year — measurably boost follow-through.",
        "mechanism": "Landmarks create a 'new me' narrative. The old self 'failed'; the new self is unburdened by that ledger.",
        "evidence": "Dai, Milkman & Riis (2014) found that gym-related searches rose sharply after temporal landmarks such as Mondays and New Year.",
        "action": "Don't wait for motivation. Wait for a landmark — or manufacture one: 'New chapter starts Tuesday, March 3.'"
    },
    {
        "topic": "Platonic Cueing / Power Posing",
        "misconception": "Body language is only about how others see you.",
        "truth": "Your posture can feed back into how confident you feel — a small effect, not a hormone switch.",
        "mechanism": "Expansive postures are associated with small shifts in felt confidence. The original hormone findings have not replicated reliably.",
        "evidence": "Carney et al. (2010) reported hormone changes from posture, but later replications were inconsistent. The more reliable takeaway is a modest change in how confident people say they feel.",
        "action": "Before a hard conversation, stand tall for 2 minutes alone. Not magic — a small, free edge."
    },
    {
        "topic": "The Fundamental Need for Autonomy",
        "misconception": "Rewards are the best motivator.",
        "truth": "Control over your own time and choices can matter more than money for sustained motivation.",
        "mechanism": "Self-Determination Theory: autonomy, competence, and relatedness are basic psychological needs. Undermine autonomy and intrinsic motivation often suffers.",
        "evidence": "Deci, Koestner & Ryan's 1999 meta-analysis found that tangible rewards can undermine intrinsic motivation for interesting tasks; the effect depends on how rewards are used.",
        "action": "Feeling burnt out? It may not be the work. It may be that you have zero say in HOW you do it. Fix the second thing."
    },
    {
        "topic": "Time Affluence",
        "misconception": "Money buys happiness directly.",
        "truth": "Buying TIME — outsourcing chores you hate — reliably raises life satisfaction more than buying stuff.",
        "mechanism": "Feeling 'time-poor' is one of the strongest negative predictors of well-being. Stuff doesn't fix it; minutes do.",
        "evidence": "Whillans et al. (2017, PNAS): people who spent money on time-saving services reported greater life satisfaction, replicated across countries.",
        "action": "Before your next impulse buy, ask: could this money buy me back 3 hours instead? Hours win."
    },
    {
        "topic": "The Spotlight of Comparison",
        "misconception": "Instagram shows you how well others are doing.",
        "truth": "It shows you their highlight reel — and you compare it to your behind-the-scenes. Rigged game.",
        "mechanism": "Upward social comparison against curated data triggers envy and self-doubt. The data itself is false.",
        "evidence": "A 2018 University of Pennsylvania experiment found that limiting social media to about 30 minutes a day reduced loneliness and depression over three weeks in that sample.",
        "action": "Compare yourself to your last 6 months. That's the only fair dataset. Unfollow the rest."
    },
    {
        "topic": "The Emotional Contagion of Loneliness",
        "misconception": "Loneliness is just being alone.",
        "truth": "Loneliness is a biological alarm; chronic loneliness is associated with health risks comparable to well-known physical risks.",
        "mechanism": "Perceived isolation triggers hypervigilance, inflammation and worse sleep. The body treats it like starvation.",
        "evidence": "Holt-Lunstad's meta-analysis (2010, 148 studies) found weak social ties were associated with about a 50% higher mortality risk — comparable to well-known health risks.",
        "action": "Text one person right now. Not to network. Just to be someone's third-degree connection. It literally adds time."
    },
    {
        "topic": "Attention Residue",
        "misconception": "Multitasking makes you efficient.",
        "truth": "Switching tasks leaves mental residue: part of your brain stays stuck on the last task.",
        "mechanism": "Every tab-switch leaves unfinished processing behind. The cost isn't the switch — it's the residue after it.",
        "evidence": "Sophie Leroy (2009): performance on the next task dropped unless the previous task was fully closed off.",
        "action": "Batch your checking. Phone, email, Slack — 3 fixed windows a day. Between them, one tab. Be boring, be fast."
    },
    {
        "topic": "Self-Compassion Beats Self-Criticism",
        "misconception": "Being hard on yourself drives improvement.",
        "truth": "Self-criticism predicts procrastination and quitting. Self-compassion predicts trying again.",
        "mechanism": "Harsh self-talk triggers threat mode — fight/flight about yourself. Threat mode is terrible for learning.",
        "evidence": "Breines & Chen (2012): people prompted to be self-compassionate after failure spent MORE time practicing to improve.",
        "action": "Talk to yourself like you'd talk to a friend who failed. Not softness — strategy."
    },
    {
        "topic": "The Effort Heuristic",
        "misconception": "Value is objective.",
        "truth": "You value things more when they look like they took effort — art, food, even people.",
        "mechanism": "Effort signals rarity and care. Your brain uses it as a shortcut for worth, and it can be faked.",
        "evidence": "Kruger et al. (2004): identical poems and paintings rated higher when described as taking more effort to produce.",
        "action": "Beware pricing that flaunts effort ('handmade', 'artisanal'). Judge the thing, not the labor story."
    },
    {
        "topic": "The Midpoint Motivation Spike",
        "misconception": "Motivation declines steadily toward a deadline.",
        "truth": "Effort often lags at the start, accelerates after the halfway point, and spikes near the end — in some goal-pursuit studies.",
        "mechanism": "At the midpoint, remaining work can finally look smaller than completed work. The shift is about perception, not a literal brain accounting switch.",
        "evidence": "Goal-pursuit research suggests perceived progress can shift effort around the midpoint; results vary by task and framing.",
        "action": "Feeling stuck early on? Break the task in half and notice the progress you've already made. Reframing the midpoint can help."
    },
    {
        "topic": "Emotional Labeling (Affect Labeling)",
        "misconception": "Naming a feeling makes it stronger.",
        "truth": "Putting feelings into words reduces amygdala activity — it's free therapy, available 24/7.",
        "mechanism": "Verbalizing engages prefrontal regions that down-regulate the fear center. 'Name it to tame it.'",
        "evidence": "Lieberman (2007): affect labeling while viewing angry faces decreased amygdala response versus watching passively.",
        "action": "Write the emotion in one sentence — 'I feel ashamed because...'. Watch the volume drop in real time."
    },
    {
        "topic": "The Two-Minute Rule",
        "misconception": "Big goals need big starts.",
        "truth": "Shrink every habit to under two minutes. The goal isn't the result — it's becoming the kind of person who starts.",
        "mechanism": "Habits fail at the startup cost, not the workload. A 'read one page' habit keeps the identity alive; volume can grow later.",
        "evidence": "Habit-formation research (Lally et al., 2010) suggests automaticity depends more on repeated consistency than on intensity; the 'two-minute' rule itself is a coaching heuristic, not a laboratory finding.",
        "action": "'Read before bed' fails. 'Read ONE page' works — and pages stack. Start stupidly small tonight."
    },
    {
        "topic": "Revenge Bedtime Procrastination",
        "misconception": "You're just bad at discipline at night.",
        "truth": "Staying up scrolling is a protest. You're reclaiming the daytime that work stole from you.",
        "mechanism": "People with low daytime autonomy sacrifice sleep for a sense of free time. The problem isn't night — it's the day.",
        "evidence": "A 2020 Frontiers in Psychology study found lower daytime control and higher evening self-regulation failure predicted bedtime procrastination in that sample.",
        "action": "Guard 30 minutes of genuinely YOUR time during the day. Your nights stop fighting for it back."
    },
    {
        "topic": "The Self-Serving Bias",
        "misconception": "Success and failure are judged fairly.",
        "truth": "You take credit for wins and blame the situation for losses. Everyone does. That's the trap.",
        "mechanism": "Protecting self-esteem feels good short-term but blocks learning — if it's never your fault, there's nothing to fix.",
        "evidence": "Meta-analysis (Mezulis et al., 2004): self-serving attribution exists across cultures, strongest in those with self-esteem to protect.",
        "action": "After your next failure, ask one question: 'What was MY 10%?' Own the 10%. Learn from it."
    },
    {
        "topic": "Flow State",
        "misconception": "Flow comes randomly.",
        "truth": "Flow has an entry formula: a challenge slightly ABOVE your skill, instant feedback, no interruptions.",
        "mechanism": "Too easy = boredom. Too hard = anxiety. The sweet edge between them triggers total absorption.",
        "evidence": "Csikszentmihalyi's experience sampling of thousands: flow reports clustered precisely at the challenge-skill balance point.",
        "action": "Pick the task version that's 4% too hard. Silence notifications. Timer on. Enter."
    },
    {
        "topic": "The Ben Franklin Effect",
        "misconception": "We help people we like.",
        "truth": "We come to like people we've helped. The action comes first; the feeling follows.",
        "mechanism": "Your brain needs a story for why you did a favor. 'I must like them' gets written retroactively.",
        "evidence": "Jecker & Landy (1969): people who'd done a researcher a favor rated him warmer than those he'd done a favor for.",
        "action": "Want to connect with someone? Ask THEM for a small favor. Works on them — and on you."
    },
    {
        "topic": "Anxiety's Useful Secret",
        "misconception": "Anxiety is a malfunction.",
        "truth": "Anxiety is your threat-detection system working — just pointed at the wrong targets.",
        "mechanism": "The system can't tell a deadline from a predator. It raises arousal to make you act. The signal is 'prepare', not 'panic'.",
        "evidence": "Reviews of the Yerkes-Dodson literature suggest moderate arousal can help vigilance tasks, but the relationship is not a simple curve for all tasks.",
        "action": "Ask your anxiety: 'What are you telling me to prepare for?' Then actually prepare. Signal received."
    },
    {
        "topic": "Gratitude's Mechanics",
        "misconception": "Gratitude is just positive thinking.",
        "truth": "Gratitude is a memory-training protocol. It forces your brain to re-scan for what's working.",
        "mechanism": "Your attention system filters ruthlessly. A gratitude practice literally reprograms what gets through the filter.",
        "evidence": "Emmons & McCullough (2003): 10 weeks of weekly gratitude lists raised well-being AND optimism versus recording hassles.",
        "action": "Three specific things tonight — not 'family', but 'the way my sister called just to check in'. Specificity is the mechanism."
    },
    {
        "topic": "The Contrast Effect",
        "misconception": "You judge things on their merits.",
        "truth": "You rarely judge something in isolation. A prior number or experience pulls your rating toward it.",
        "mechanism": "Perception is comparative. An average apartment looks better after a terrible one. A compliment lands flat after a great one. The reference point does much of the work.",
        "evidence": "Northcraft & Neale (1987): in a real-estate appraisal task, both experts and amateurs adjusted insufficiently from a manipulated listing price — an anchoring result used here to illustrate relative judgment.",
        "action": "Sequence your life deliberately: hard things first, rewards after. Your brain will rate the rewards higher."
    },
    {
        "topic": "The IKEA Effect",
        "misconception": "Things have fixed value.",
        "truth": "You overvalue anything you helped build — furniture, software, ideas, teams.",
        "mechanism": "Labor creates attachment. Your effort gets woven into the object's worth, inflating it far beyond market value.",
        "evidence": "Norton, Mochon & Ariely (2012): people's willingness to pay for self-assembled IKEA items rose sharply versus identical pre-built ones.",
        "action": "Want people to care about the project? Let them build a part of it. Ownership is manufactured by effort."
    },
]

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Phase 6A: claims audit + validation gate
# ---------------------------------------------------------------------------
# Every BANK topic is audited here before a package may be accepted.
#   "verified"  - citation and claim checked against the published source.
#   "qualified" - wording softened to what the evidence supports.
#   "removed"   - an unsupported number, study or mechanism was removed.
# The gate also blocks known-bad strings so a future edit cannot silently
# reintroduce a fabricated statistic.
CLAIM_AUDIT = {
    "Dopamine Detox": ("qualified", "Removed the unverified 2020 Cambridge study; kept reward-prediction-error framing as a qualified description."),
    "Negativity Bias": ("qualified", "Removed the unsupported '~5x' multiplier; kept Baumeister (2001)."),
    "Spotlight Effect": ("verified", "Gilovich, Medvec & Savitsky (2000); ~46% estimated vs ~23% actual."),
    "Implementation Intentions": ("verified", "Gollwitzer & Sheeran meta-analysis (94 studies)."),
    "The Zeigarnik Effect": ("qualified", "Early waiter observation qualified; later work concerns unfinished-goal tension."),
    "Emotional Granularity": ("qualified", "2017 Emotion study retained with softer causal wording."),
    "Hedonic Adaptation": ("qualified", "Brickman (1978) retained; baseline convergence described as imperfect."),
    "The Mere Exposure Effect": ("verified", "Zajonc (1968)."),
    "Decision Fatigue": ("qualified", "Danziger et al. (2011) retained but explicitly described as contested."),
    "Social Contagion": ("qualified", "Fowler & Christakis (2008) retained; causal claims marked contested."),
    "Loss Aversion": ("verified", "Kahneman & Tversky prospect theory (1979); ~2x estimate."),
    "The Peak-End Rule": ("verified", "Kahneman cold-water experiment."),
    "Cognitive Dissonance": ("verified", "Festinger & Carlsmith (1959)."),
    "Parasympathetic Breathing": ("qualified", "2017 Frontiers review retained; cortisol effects qualified."),
    "The Dunning-Kruger Effect": ("verified", "Kruger & Dunning (1999)."),
    "Habit Stacking": ("removed", "Removed the fabricated 2019 'doubled adherence' claim; kept Fogg anchoring as qualified practice."),
    "Ego Depletion Myth": ("qualified", "Job, Dweck & Walton (2010) retained; 'no drop' softened to 'less of a drop'."),
    "The Takeaway Effect": ("verified", "Worchel cookie-jar study (1975)."),
    "Sleep & Memory Consolidation": ("removed", "Removed the unverified 2021 Nature / 40% claim; replaced with general sleep-memory evidence."),
    "Anchoring": ("verified", "Tversky & Kahneman (1974) roulette-wheel study; median UN estimates about 25% vs 45%."),
    "The Progress Principle": ("verified", "Amabile & Kramer diary research (~12,000 entries)."),
    "Egocentric Bias": ("verified", "Ross & Sicoly (1979), JPSP 37, 322-336; self-share estimates exceeded 100%."),
    "The Paradox of Choice": ("removed", "Removed invented '57 choices / 56 others / 57 tabs'; jam study retained with in-study wording."),
    "Post-Traumatic Growth": ("qualified", "50-70% softened to roughly half to two-thirds; distress caveat added."),
    "Temptation Bundling": ("verified", "Milkman gym study (2014); ~51% qualified to that sample."),
    "Illusion of Transparency": ("verified", "Gilovich, Savitsky & Medvec (1998)."),
    "Fundamental Attribution Error": ("verified", "Ross (1977)."),
    "Cognitive Reappraisal": ("verified", "Brooks (2014) anxiety-as-excitement study."),
    "The Fresh Start Effect": ("qualified", "Removed the unsupported ~82% figure; kept the temporal-landmark finding."),
    "Platonic Cueing / Power Posing": ("removed", "Hormone claims did not replicate reliably; replaced with the small self-reported confidence effect."),
    "The Fundamental Need for Autonomy": ("qualified", "Corrected '2017 meta-analysis' to Deci, Koestner & Ryan (1999); softened autonomy primacy."),
    "Time Affluence": ("verified", "Whillans et al. (2017, PNAS)."),
    "The Spotlight of Comparison": ("qualified", "2018 UPenn experiment retained; sample and duration qualified."),
    "The Emotional Contagion of Loneliness": ("qualified", "Removed the '15 cigarettes' comparison; Holt-Lunstad (2010) retained with association wording."),
    "Attention Residue": ("qualified", "Leroy (2009) retained; removed the unsupported '20+ minutes' figure."),
    "Self-Compassion Beats Self-Criticism": ("verified", "Breines & Chen (2012)."),
    "The Effort Heuristic": ("verified", "Kruger et al. (2004)."),
    "The Midpoint Motivation Spike": ("removed", "Removed the unverifiable 'Amit Kabeli & Amar' sushi study and 'fake landmarks' claim; replaced with qualified goal-pursuit wording."),
    "Emotional Labeling (Affect Labeling)": ("verified", "Lieberman (2007)."),
    "The Two-Minute Rule": ("qualified", "Cited Lally et al. (2010) only for consistency; the two-minute rule is labelled a coaching heuristic."),
    "Revenge Bedtime Procrastination": ("qualified", "2020 Frontiers study retained with in-sample wording."),
    "The Self-Serving Bias": ("verified", "Mezulis et al. (2004) meta-analysis."),
    "Flow State": ("verified", "Csikszentmihalyi experience-sampling research."),
    "The Ben Franklin Effect": ("verified", "Jecker & Landy (1969)."),
    "Anxiety's Useful Secret": ("qualified", "Yerkes-Dodson relationship qualified; removed the vague '2019 review' claim."),
    "Gratitude's Mechanics": ("verified", "Emmons & McCullough (2003), 10-week study."),
    "The Contrast Effect": ("qualified", "Northcraft & Neale (1987) manipulated listing price in a real-estate appraisal task; this is an anchoring study used to illustrate relative judgment, not a direct contrast-effect experiment."),
    "The IKEA Effect": ("verified", "Norton, Mochon & Ariely (2012)."),
}

# Explicit verification taxonomy. "verified" means the citation and claim were
# checked against the published source; "qualified" means the wording was
# limited to what the evidence supports; "removed" means an unsupported claim
# was deleted. A novel statistic or study attribution that static patterns
# cannot confirm is never called verified: it becomes
# "needs_human_verification" and is rejected before acceptance.
CLAIM_STATUS_VERIFIED = "verified"
CLAIM_STATUS_QUALIFIED = "qualified"
CLAIM_STATUS_REMOVED = "removed"
CLAIM_STATUS_NEEDS_HUMAN = "needs_human_verification"
CLAIM_STATUSES = (
    CLAIM_STATUS_VERIFIED,
    CLAIM_STATUS_QUALIFIED,
    CLAIM_STATUS_REMOVED,
    CLAIM_STATUS_NEEDS_HUMAN,
)

BANNED_CLAIM_PATTERNS = (
    (r"\b57\s+(?:choices|tabs)\b", "invented 57-choice statistic"),
    (r"\b56\s+others\b", "invented 56-others statistic"),
    (r"\b99\s*%\s+of\s+people\b", "fabricated 99% statistic"),
    (r"\b2017\s+meta-analysis\b", "misattributed 2017 Deci meta-analysis"),
    (r"\bamit\s+kabeli\b", "unverifiable sushi-study citation"),
    (r"\bsushi\s+diners\b", "unverifiable sushi-study claim"),
    (r"\b40\s*%\s+better\s+recall\b", "unverified 40% sleep-recall figure"),
    (r"\bdoubled\s+adherence\b", "fabricated habit-stacking statistic"),
    (r"\b15\s+cigarettes\b", "unsupported loneliness equivalence"),
    # The old pattern put \b after '%', where no word boundary can exist, so it
    # never matched. Accept both '%' and 'percent'.
    (r"\b82\s*(?:%|percent)[^.]*\bgym\b", "unsupported fresh-start figure"),
)

# Novel-claim detection. These patterns are deliberately narrow: they find
# precise statistics and study attributions, then compare them with the audited
# BANK entry. They do not attempt to prove a claim true.
_PRECISE_STAT_PATTERNS = (
    (re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:%|percent)(?=\W|$)", re.I),
     "percent"),
    (re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:x|times)\b", re.I),
     "multiplier"),
    # The lookbehind also excludes hex colours (#000000) and dimensions.
    (re.compile(r"(?<![#\w.])(\d{1,3}(?:,\d{3})+)(?![\w.])"), "count"),
    (re.compile(r"(?<![#\w.])(\d{3,})(?![\w.])"), "count"),
)
_AUTHOR_YEAR_PAREN = re.compile(
    r"\b([A-Z][A-Za-z'\-]+(?:\s*(?:,|&|and)\s*[A-Z][A-Za-z'\-]+){0,3})"
    r"\s*\(((?:19|20)\d{2})(?:[^)]*)\)")
_AUTHOR_YEAR_ETAL = re.compile(
    r"\b([A-Z][A-Za-z'\-]+)\s+et\s+al\.?,?\s*\(?\s*((?:19|20)\d{2})")
_AUTHOR_YEAR_POSSESSIVE = re.compile(
    r"\b([A-Z][A-Za-z'\-]+(?:\s*(?:,|&|and)\s*[A-Z][A-Za-z'\-]+){1,3})"
    r"'s\s+((?:19|20)\d{2})")
_STUDY_YEAR_AFTER = re.compile(
    r"\b(?:study|studies|research|experiment|meta-analysis|review|trial)\b"
    r"[^.!?]{0,80}?\b((?:19|20)\d{2})\b", re.I)
_STUDY_YEAR_BEFORE = re.compile(
    r"\b((?:19|20)\d{2})\b[^.!?]{0,80}?\b"
    r"(?:study|studies|research|experiment|meta-analysis|review|trial)\b", re.I)


class ClaimValidationError(ValueError):
    """Raised when a package contains an unaudited or banned factual claim."""


def _iter_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


# Novel-claim detection is limited to copy that can carry a factual claim.
# Technical production notes (CapCut canvas size, bitrate, "30% volume") are
# deliberately excluded so a specification is not mistaken for a statistic.
_CLAIM_FIELDS = ("topic", "title", "titles", "hook", "truth", "mechanism",
                 "description", "narration")


def _iter_claim_strings(pkg):
    for field in _CLAIM_FIELDS:
        if field in pkg:
            yield from _iter_strings(pkg.get(field))
    for scene in pkg.get("scenes") or []:
        if isinstance(scene, dict):
            yield from _iter_strings(scene.get("overlay"))


def _normalise_number(value):
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return ("%.3f" % number).rstrip("0").rstrip(".")


def _normalise_author(name):
    parts = re.split(r"[^A-Za-z]+", str(name or ""))
    stop = {"and", "et", "al"}
    return tuple(sorted(part.lower() for part in parts
                        if part and part.lower() not in stop))


def _extract_claim_evidence(text):
    """Extract precise stats, author-year pairs and study years from text."""
    text = str(text or "")
    stats, attributions, study_years = set(), set(), set()
    for pattern, kind in _PRECISE_STAT_PATTERNS:
        for match in pattern.finditer(text):
            raw = match.group(1).replace(",", "")
            try:
                value = _normalise_number(raw)
            except (TypeError, ValueError):
                continue
            if kind == "percent":
                stats.add(value + "%")
            elif kind == "multiplier":
                stats.add(value + "x")
            else:
                # A bare 3-4 digit number is usually a year, not a statistic.
                if 1900 <= int(float(raw)) <= 2099:
                    continue
                # Zero carries no evidential weight (and catches stray zeros).
                if float(raw) == 0:
                    continue
                stats.add(value)
    for pattern in (_AUTHOR_YEAR_PAREN, _AUTHOR_YEAR_ETAL,
                    _AUTHOR_YEAR_POSSESSIVE):
        for match in pattern.finditer(text):
            author = _normalise_author(match.group(1))
            if author:
                attributions.add((author, match.group(2)))
                # A cited year is also a study year for the same claim.
                study_years.add(match.group(2))
    for pattern in (_STUDY_YEAR_AFTER, _STUDY_YEAR_BEFORE):
        for match in pattern.finditer(text):
            study_years.add(match.group(1))
    return {"stats": stats, "attributions": attributions,
            "study_years": study_years}


def audit_bank():
    """Return a list of audit problems for the static BANK (empty is good)."""
    issues = []
    topics = {entry.get("topic") for entry in BANK}
    for topic in sorted(t for t in topics if t):
        if topic not in CLAIM_AUDIT:
            issues.append("BANK topic is not audited: %s" % topic)
    for topic, audit in CLAIM_AUDIT.items():
        if topic not in topics:
            issues.append("CLAIM_AUDIT names a missing BANK topic: %s" % topic)
        if not isinstance(audit, (tuple, list)) or len(audit) != 2:
            issues.append("CLAIM_AUDIT entry is malformed: %s" % topic)
            continue
        status, note = audit
        if status not in CLAIM_STATUSES:
            issues.append("CLAIM_AUDIT has an unknown status for %s: %s"
                          % (topic, status))
        if not str(note or "").strip():
            issues.append("CLAIM_AUDIT has no note for %s" % topic)
    for entry in BANK:
        blob = "\n".join(_iter_strings(entry))
        for pattern, label in BANNED_CLAIM_PATTERNS:
            if re.search(pattern, blob, re.I):
                issues.append("%s: %s" % (entry.get("topic"), label))
    return issues


def classify_claims(pkg):
    """Classify a package without raising.

    Returns the audited status plus any novel claims that static validation
    cannot confirm. A package with novel claims is reported as
    ``needs_human_verification`` even when the topic itself is audited.
    """
    topic = str(pkg.get("topic") or "").strip()
    if not topic:
        return {"topic": "", "status": CLAIM_STATUS_NEEDS_HUMAN,
                "audit_status": None, "novel_claims": [],
                "error": "package topic is missing or empty"}
    audit = CLAIM_AUDIT.get(topic)
    if not audit:
        return {"topic": topic, "status": CLAIM_STATUS_NEEDS_HUMAN,
                "audit_status": None, "novel_claims": [],
                "error": "package topic is not in the claims audit"}
    status, note = audit
    if status not in CLAIM_STATUSES:
        return {"topic": topic, "status": CLAIM_STATUS_NEEDS_HUMAN,
                "audit_status": status, "novel_claims": [],
                "error": "audit status is unknown: %s" % status}
    entry = next((item for item in BANK if item.get("topic") == topic), None)
    allowed = _extract_claim_evidence("\n".join(_iter_strings(entry or {})))
    novel = []
    for text in _iter_claim_strings(pkg):
        found = _extract_claim_evidence(text)
        for value in sorted(found["stats"] - allowed["stats"]):
            novel.append({"kind": "precise_statistic", "value": value,
                          "text": text[:160]})
        for author, year in sorted(
                found["attributions"] - allowed["attributions"]):
            novel.append({"kind": "study_attribution",
                          "value": "%s (%s)" % (" ".join(author), year),
                          "text": text[:160]})
        for year in sorted(found["study_years"] - allowed["study_years"]):
            novel.append({"kind": "study_year", "value": year,
                          "text": text[:160]})
    effective = CLAIM_STATUS_NEEDS_HUMAN if novel else status
    return {"topic": topic, "status": effective, "audit_status": status,
            "note": note, "novel_claims": novel, "error": None}


def validate_claims(pkg=None):
    """Claims gate used before a package is written or accepted.

    With no package, validates the static BANK. With a package, rejects a
    missing/empty/unaudited topic, banned strings, and any precise statistic or
    study attribution that is not supported by the audited BANK entry. Such a
    novel claim is labelled ``needs_human_verification`` and is never accepted
    as verified.
    """
    issues = audit_bank()
    if issues:
        raise ClaimValidationError("; ".join(issues))
    if pkg is None:
        return {"ok": True, "checked": 0, "bank_topics": len(CLAIM_AUDIT)}

    topic = str(pkg.get("topic") or "").strip()
    if not topic:
        raise ClaimValidationError("package topic is missing or empty")
    if topic not in CLAIM_AUDIT:
        raise ClaimValidationError("package topic is not in the claims audit: %s"
                                   % topic)
    strings = list(_iter_strings(pkg))
    for text in strings:
        for pattern, label in BANNED_CLAIM_PATTERNS:
            if re.search(pattern, text, re.I):
                raise ClaimValidationError("%s in package text: %r"
                                           % (label, text[:120]))
    classification = classify_claims(pkg)
    if classification["novel_claims"]:
        details = "; ".join(
            "%s %r" % (item["kind"], item["value"])
            for item in classification["novel_claims"][:5])
        raise ClaimValidationError(
            "needs_human_verification: %d unsupported claim(s) that static "
            "validation cannot confirm (%s). Human fact-check required."
            % (len(classification["novel_claims"]), details))
    return {
        "ok": True,
        "topic": topic,
        "status": classification["status"],
        "audit_status": classification["audit_status"],
        "checked": len(strings),
        "bank_topics": len(CLAIM_AUDIT),
        "novel_claims": [],
        "requires_human_verification": [],
    }


# Variant pools (picked deterministically per-day so output varies)
# ---------------------------------------------------------------------------
TITLE_PATTERNS = [
    "The {topic} Trick Your Brain Hides From You",
    "Why {topic} Controls Your Life (Without You Knowing)",
    "Psychologists Beg You To Understand {topic}",
    "{topic}: The Quick Explanation That Changes Everything",
    "This Is Why {topic} Feels Unstoppable",
    "Your Brain Uses {topic} Against You — Here's the Fix",
    "The Dark Truth About {topic}",
    "What {topic} Actually Is (Most People Get It Wrong)",
]

HOOKS = [
    "Most people get this completely backwards.",
    "Your brain is doing this to you right now.",
    "This explains something about your last bad week.",
    "You were never taught this. You should have been.",
    "Watch this before you blame yourself again.",
    "Psychologists have studied this for decades.",
    "There's a pattern behind your mood you haven't named.",
    "Once you see this, you can't unsee it.",
]

SCENE_TIMES = [(0, 3), (3, 15), (15, 32), (32, 48), (48, 60)]
SCENE_ROLES = ["HOOK", "SETUP", "MECHANISM", "PROOF / CONTRAST", "PAYOFF / CTA"]


def _fixed_timing():
    """Planned fixed 60s timing; narrator.py rewrites this after real speech."""
    return {
        "mode": "fixed",
        "source": "generated",
        "total_seconds": float(SCENE_TIMES[-1][1]),
        "windows": [[float(start), float(end)] for start, end in SCENE_TIMES],
    }

MD_TAGS = [
    "psychology", "psychologyshorts", "mindforge", "brainscience", "mentalhealth",
    "neuroscience", "selfimprovement", "psychologyfacts", "humanbehavior", "mindset",
]

# ---------------------------------------------------------------------------
# Phase 1 data files: hook bank, content map, prompt templates
# ---------------------------------------------------------------------------
# Topic statuses. "made", "proven" and "remix" mean "do not pick this again
# unless the whole bank is exhausted"; "skipped" stays available.
CONTENT_STATUSES = ("proven", "made", "remix", "skipped")
BLOCKED_STATUSES = ("proven", "made", "remix")


def _read_json(path, label):
    """Read a JSON object, returning {} (with a warning) on any problem."""
    try:
        p = Path(path)
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            print(f"[warn] {label} must contain a JSON object; ignoring it.",
                  file=sys.stderr)
    except (json.JSONDecodeError, OSError, ValueError) as e:
        print(f"[warn] {label} unreadable ({e}); using built-in fallback.",
              file=sys.stderr)
    return {}


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty_perf():
    return {"views": None, "median_ratio": None, "retention": None,
            "score": None, "samples": 0}


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _backup_if_corrupt(path):
    """Keep a .corrupt copy before a fallback save overwrites a bad data file."""
    p = Path(path)
    try:
        if p.exists():
            json.loads(p.read_text(encoding="utf-8"))
            return
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    try:
        if p.exists():
            p.with_name(p.name + ".corrupt").write_bytes(p.read_bytes())
    except OSError:
        pass


# --- hook bank --------------------------------------------------------------
def _default_hook_bank():
    """Legacy fallback: the original 8 built-in hooks, with usage metadata."""
    return {
        "version": 1,
        "updated_at": None,
        "categories": {"legacy": "Original built-in hooks (fallback only)."},
        "hooks": [
            {
                "id": f"hk_legacy_{i:02d}",
                "text": text,
                "category": "legacy",
                "tags": [],
                "used_count": 0,
                "used_dates": [],
                "last_used": None,
                "performance": _empty_perf(),
            }
            for i, text in enumerate(HOOKS, 1)
        ],
    }


def load_hook_bank():
    """Load + normalise content/hook_bank.json. Never raises."""
    data = _read_json(HOOK_BANK_FILE, "hook_bank.json")
    raw = data.get("hooks")
    if not isinstance(raw, list):
        return _default_hook_bank()

    hooks, seen = [], set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        hid = str(item.get("id") or f"hk_{i + 1:03d}").strip()
        if not hid or hid in seen:
            hid = f"hk_auto_{i + 1:03d}"
        seen.add(hid)
        used_dates = sorted({str(d) for d in item.get("used_dates") or [] if d})
        used_count = max(_as_int(item.get("used_count")), len(used_dates))
        perf = _empty_perf()
        if isinstance(item.get("performance"), dict):
            perf.update({k: v for k, v in item["performance"].items() if k in perf})
        hooks.append({
            "id": hid,
            "text": text.strip(),
            "category": str(item.get("category") or "general").strip() or "general",
            "tags": [str(t) for t in item.get("tags") or [] if t],
            "used_count": used_count,
            "used_dates": used_dates,
            "last_used": item.get("last_used"),
            "performance": perf,
        })
    if not hooks:
        return _default_hook_bank()
    data["version"] = _as_int(data.get("version"), 1) or 1
    data["hooks"] = hooks
    if not isinstance(data.get("categories"), dict):
        data["categories"] = {}
    return data


def save_hook_bank(bank):
    _backup_if_corrupt(HOOK_BANK_FILE)
    out = dict(bank)
    out["updated_at"] = _now_iso()
    HOOK_BANK_FILE.write_text(json.dumps(out, indent=2, ensure_ascii=False),
                              encoding="utf-8")


# --- content map ------------------------------------------------------------
def _new_topic_entry(status="made", date=None):
    return {
        "status": status,
        "dates": [date] if date else [],
        "video_ids": [],
        "hook_ids": [],
        "scores": {"views": None, "median_ratio": None,
                   "retention": None, "score": None},
        "last_generated": date,
    }


def load_content_map(state=None):
    """Load content/content_map.json and merge legacy state.json history.

    state.json stays authoritative for the workflow; the content map is the
    permanent superset that also records status, hook provenance and scores.
    A corrupt or missing map simply falls back to what state.json knows.
    """
    data = _read_json(CONTENT_MAP_FILE, "content_map.json")
    topics = {}
    raw_topics = data.get("topics")
    if isinstance(raw_topics, dict):
        for topic, entry in raw_topics.items():
            if not isinstance(topic, str) or not isinstance(entry, dict):
                continue
            dates = sorted({str(d) for d in entry.get("dates") or [] if d})
            status = entry.get("status")
            if status not in CONTENT_STATUSES:
                status = "made"
            out = _new_topic_entry(status, dates[-1] if dates else None)
            out["dates"] = dates
            out["video_ids"] = [str(v) for v in entry.get("video_ids") or [] if v]
            out["hook_ids"] = [str(h) for h in entry.get("hook_ids") or [] if h]
            if isinstance(entry.get("scores"), dict):
                out["scores"].update(
                    {k: v for k, v in entry["scores"].items() if k in out["scores"]})
            out["last_generated"] = entry.get("last_generated") or (
                dates[-1] if dates else None)
            topics[topic] = out

    cmap = dict(data)
    cmap.update({
        "version": _as_int(data.get("version"), 1) or 1,
        "statuses": list(CONTENT_STATUSES),
        "topics": topics,
        "date_index": {},
    })
    raw_index = data.get("date_index")
    if isinstance(raw_index, dict):
        for d, item in raw_index.items():
            if isinstance(item, dict) and item.get("topic"):
                cmap["date_index"][str(d)] = {
                    "topic": str(item["topic"]),
                    "hook_id": item.get("hook_id"),
                }
                if item.get("source"):
                    cmap["date_index"][str(d)]["source"] = str(item["source"])

    # --- legacy state.json merge (never forget an already-used topic) ------
    if isinstance(state, dict):
        by_date = state.get("topics_by_date")
        if isinstance(by_date, dict):
            for d, topic in by_date.items():
                if not isinstance(topic, str) or not topic:
                    continue
                entry = topics.setdefault(topic, _new_topic_entry("made"))
                if str(d) not in entry["dates"]:
                    entry["dates"].append(str(d))
                    entry["dates"].sort()
                entry["last_generated"] = max(
                    x for x in (entry["last_generated"], str(d)) if x)
                cmap["date_index"].setdefault(
                    str(d), {"topic": topic, "hook_id": None})
        for topic in state.get("used_topics") or []:
            if isinstance(topic, str) and topic:
                topics.setdefault(topic, _new_topic_entry("made"))
    return cmap


def save_content_map(cmap):
    _backup_if_corrupt(CONTENT_MAP_FILE)
    out = dict(cmap)
    out["version"] = _as_int(out.get("version"), 1) or 1
    out["statuses"] = list(CONTENT_STATUSES)
    out["updated_at"] = _now_iso()
    CONTENT_MAP_FILE.write_text(json.dumps(out, indent=2, ensure_ascii=False),
                                encoding="utf-8")


# --- prompt templates -------------------------------------------------------
def load_prompt(name, fallback=""):
    """Read prompts/<name>.md if present; otherwise use the inline fallback."""
    path = PROMPTS_DIR / f"{name}.md"
    try:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
    except OSError as e:
        print(f"[warn] could not read prompts/{name}.md ({e}); using fallback.",
              file=sys.stderr)
    return fallback


def fill_prompt(template, **variables):
    """Replace {{name}} placeholders; unknown placeholders become empty."""
    return re.sub(r"\{\{(\w+)\}\}",
                  lambda m: str(variables.get(m.group(1), "")), template)


# ---------------------------------------------------------------------------
# Phase 2: optional research interface (read-only, fail-soft)
# ---------------------------------------------------------------------------
def _research_enabled():
    raw = os.environ.get(RESEARCH_ENV_VAR)
    if raw is None:
        return True
    return str(raw).strip().lower() not in {
        "0", "false", "off", "no", "none", "disabled"}


def _parse_research_time(text):
    if not text:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        value = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def load_research_recommendations(now=None):
    """Return (research_report, reason). Never raises.

    The gate is intentionally strict: schema v1, fresh timestamp, and at least
    one topic. Anything else returns (None, reason) and Phase 1 continues.
    """
    if not _research_enabled():
        return None, "disabled"
    try:
        path = Path(RESEARCH_LATEST_FILE)
        if not path.exists():
            return None, "missing"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        print(f"[warn] research latest.json unreadable ({exc}); using Phase 1.",
              file=sys.stderr)
        return None, "invalid"
    if not isinstance(data, dict):
        return None, "invalid"
    if _as_int(data.get("schema_version"), 0) != RESEARCH_SCHEMA_VERSION:
        return None, "schema_mismatch"
    generated = _parse_research_time(data.get("generated_at"))
    if generated is None:
        return None, "no_timestamp"
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    age_days = (current - generated).total_seconds() / 86400.0
    if age_days > RESEARCH_MAX_AGE_DAYS:
        return None, "stale"
    if age_days < -1.0:
        return None, "future_timestamp"
    topics = data.get("topics")
    if not isinstance(topics, list) or not topics:
        return None, "no_topics"
    return data, "ok"


def _blocked_topics(state, cmap):
    """Topics that must not be picked again (shared by both selectors)."""
    blocked = set(state.get("used_topics") or [])
    blocked |= set((state.get("topics_by_date") or {}).values())
    for topic, entry in (cmap.get("topics") or {}).items():
        if entry.get("status") in BLOCKED_STATUSES or entry.get("dates"):
            blocked.add(topic)
    return blocked


def _research_pick(state, cmap):
    """Pick the best fresh in-bank research topic, or None."""
    report, _reason = load_research_recommendations()
    if report is None:
        return None
    bank_index = {item["topic"]: i for i, item in enumerate(BANK)}
    blocked = _blocked_topics(state, cmap)
    # New reports expose a separately capped `recommendations` list selected
    # from the full ranked topics. Prefer it when present; fall back to
    # `topics` for older or hand-written reports.
    rows = report.get("recommendations")
    if not isinstance(rows, list) or not rows:
        rows = report.get("topics") or []
    for row in rows:
        if not isinstance(row, dict) or row.get("in_bank") is not True:
            continue
        # Fail closed: an older/malformed row without an explicit accepted=true
        # must not be used for generation.
        if row.get("accepted") is not True:
            continue
        if row.get("blocked") is True:
            continue
        topic = row.get("bank_topic")
        if not isinstance(topic, str):
            continue
        index = bank_index.get(topic)
        if index is None or topic in blocked:
            continue
        mode = str(report.get("mode") or "unknown")
        return index, f"research:{mode}"
    return None


def _pick_topic_with_source(state, date_str):
    """4-tuple variant of pick_topic: (index, used, mode, source).

    `pick_topic` keeps its original 3-tuple contract for Phase 1 callers.
    """
    cmap = load_content_map(state)
    used = set(state.get("used_topics") or [])

    # A date that already has a recorded topic keeps that topic + source, so
    # --force stays idempotent even when research data changed meanwhile.
    index = (cmap.get("date_index") or {}).get(date_str)
    if isinstance(index, dict) and index.get("topic"):
        for i, item in enumerate(BANK):
            if item["topic"] == index["topic"]:
                status = (cmap["topics"].get(index["topic"]) or {}).get("status")
                mode = "remix" if status == "remix" else "fresh"
                return i, sorted(used), mode, str(index.get("source") or "phase1")

    picked = _research_pick(state, cmap)
    if picked is not None:
        research_index, source = picked
        return research_index, sorted(used), "fresh", source

    bank_index, used_list, mode = pick_topic(state, date_str)
    return bank_index, used_list, mode, "phase1"


# ---------------------------------------------------------------------------
# Deterministic daily selection
# ---------------------------------------------------------------------------
def load_state():
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("used_topics", [])
                data.setdefault("history", [])
                data.setdefault("topics_by_date", {})
                if not isinstance(data["used_topics"], list):
                    data["used_topics"] = []
                if not isinstance(data["history"], list):
                    data["history"] = []
                if not isinstance(data["topics_by_date"], dict):
                    data["topics_by_date"] = {}
                return data
        except (json.JSONDecodeError, OSError):
            print("[warn] state.json is corrupt; starting with a fresh state.", file=sys.stderr)
    return {"used_topics": [], "history": [], "topics_by_date": {}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def _slug(text):
    """Make a topic safe for hashtags: lowercase, no spaces or special chars."""
    cleaned = "".join(c for c in text.lower() if c.isalnum())
    return cleaned or "psychology"


def _format_title(pattern, topic):
    """Fill a title pattern without doubling an article.

    Some bank topics already start with "The", which used to turn
    "The {topic} Trick" into "The The ... Trick".
    """
    title = pattern.format(topic=topic)
    return re.sub(r"\bThe\s+The\b", "The", title, flags=re.IGNORECASE)


def pick_topic(state, date_str):
    """Deterministic per date. Returns (bank_index, used_topics, mode).

    mode is "fresh" when an unused topic exists, and "remix" only after every
    bank topic has been used at least once. The old blind reset is gone: a
    recycle is now deliberate and recorded as remix in content_map.json.
    """
    cmap = load_content_map(state)
    used = set(state.get("used_topics") or [])

    # A date that already has a recorded topic regenerates that same topic, so
    # `--force` is idempotent instead of silently swapping the topic.
    index = (cmap.get("date_index") or {}).get(date_str)
    if isinstance(index, dict) and index.get("topic"):
        for i, item in enumerate(BANK):
            if item["topic"] == index["topic"]:
                status = (cmap["topics"].get(index["topic"]) or {}).get("status")
                mode = "remix" if status == "remix" else "fresh"
                return i, sorted(used), mode

    blocked = _blocked_topics(state, cmap)

    seed = int(hashlib.sha256(date_str.encode()).hexdigest()[:8], 16)
    available = [i for i in range(len(BANK)) if BANK[i]["topic"] not in blocked]
    if available:
        return available[seed % len(available)], sorted(used), "fresh"

    # Every topic has been used: recycle the least recent ones on purpose.
    def last_used(i):
        topic = BANK[i]["topic"]
        dates = [d for d in (cmap["topics"].get(topic) or {}).get("dates") or []
                 if d != date_str]
        return (max(dates) if dates else "", i)

    order = sorted(range(len(BANK)), key=last_used)
    pool = order[:8] if len(order) >= 8 else order
    return pool[seed % len(pool)], sorted(used), "remix"


def select_hook(bank, date_str, topic):
    """Pick the least-used hook; deterministic for a given date + topic."""
    hooks = (bank or {}).get("hooks") or []
    if not hooks:
        return None
    counts = [_as_int(h.get("used_count")) for h in hooks]
    least = min(counts)
    pool = [h for h, c in zip(hooks, counts) if c == least]
    pool.sort(key=lambda h: str(h.get("id") or ""))
    seed = int(hashlib.sha256(
        f"{date_str}|{topic}|hook".encode()).hexdigest()[:8], 16)
    return pool[seed % len(pool)]


def _hook_for_date(bank, cmap, date_str, topic):
    """Reuse the hook already recorded for this date, so reruns are identical."""
    index = (cmap.get("date_index") or {}).get(date_str)
    if isinstance(index, dict) and index.get("topic") == topic and index.get("hook_id"):
        for hook in bank.get("hooks") or []:
            if hook.get("id") == index["hook_id"]:
                return hook
    return select_hook(bank, date_str, topic)


def generate_package(date_str):
    """Build the content package plus selection metadata.

    Returns (pkg, meta) where meta = {"topic_index", "mode", "hook_id"}.
    Pure read-only: nothing is persisted here, so tests and callers can build
    any number of packages without touching production state.
    """
    state = load_state()
    cmap = load_content_map(state)
    idx, used, mode, source = _pick_topic_with_source(state, date_str)
    entry = BANK[idx]
    seed = int(hashlib.sha256((date_str + entry["topic"]).encode()).hexdigest()[:8], 16)
    rng = random.Random(seed)

    topic = entry["topic"]
    title = _format_title(TITLE_PATTERNS[seed % len(TITLE_PATTERNS)], topic)
    alt_titles = [_format_title(p, topic) for p in TITLE_PATTERNS]
    alt_titles.remove(title)
    rng.shuffle(alt_titles)

    # Phase 1: prefer the least-used banked hook; fall back to the legacy list
    # if the bank is missing or empty. Either way the output is deterministic.
    hook_bank = load_hook_bank()
    hook_entry = _hook_for_date(hook_bank, cmap, date_str, topic)
    if hook_entry:
        hook = hook_entry["text"]
        hook_id = hook_entry["id"]
    else:
        hook = HOOKS[seed % len(HOOKS)]
        hook_id = None
    topic_slug = _slug(topic)
    tags = sorted(set(MD_TAGS + [topic_slug]))
    tag_str = ", ".join("#" + t for t in tags)

    # ---- 5-scene stickman script (60s total) --------------------------------
    scenes = [
        {
            "role": SCENE_ROLES[0],
            "time": "0:00 - 0:03",
            "duration": "3s",
            "visual": (
                "Stickman stares at viewer, blank face. A question mark pulses above his head. "
                "Black background, single white stick figure, thick lines."
            ),
            "overlay": hook.upper(),
            "overlay_style": "Large bold, white, center screen. Pop-in animation at 0.2s.",
        },
        {
            "role": SCENE_ROLES[1],
            "time": "0:03 - 0:15",
            "duration": "12s",
            "visual": (
                f"Stickman says/thinks the common belief. Show a speech bubble: '{entry['misconception']}' "
                f"Then a red X strikes through it. Stickman's expression changes to confusion."
            ),
            "overlay": entry["misconception"].upper() + "  ✗",
            "overlay_style": "Speech-bubble style text, then red ✗ stamp over it at 0:08.",
        },
        {
            "role": SCENE_ROLES[2],
            "time": "0:15 - 0:32",
            "duration": "17s",
            "visual": (
                "Split screen: left stickman operates on 'auto' (gear icons spinning above head), "
                "right stickman 'sees the loop' (lightbulb). Simple line arrows connect them."
            ),
            "overlay": _wrap(entry["truth"]),
            "overlay_style": "Lower third, medium bold, white with thin black outline, appears at 0:16.",
        },
        {
            "role": SCENE_ROLES[3],
            "time": "0:32 - 0:48",
            "duration": "16s",
            "visual": (
                "Stickman points at a simple chart/blackboard sketch on the wall "
                "(upward line or two contrasting bars). Keep drawing minimal: 2 shapes max."
            ),
            "overlay": _wrap(entry["evidence"], short=True),
            "overlay_style": "Side panel text (right of stickman), medium size, yellow highlight bar behind key words.",
        },
        {
            "role": SCENE_ROLES[4],
            "time": "0:48 - 0:60",
            "duration": "12s",
            "visual": (
                "Stickman performs the action (use a simple matching prop: phone, pen, shoe, bed). "
                "Then he turns to camera, slight nod. Channel name appears."
            ),
            "overlay": _wrap(entry["action"]),
            "overlay_style": "Center screen, bold, white. Then 'MINDFORGE' logo-text fades in bottom center at 0:55.",
        },
    ]

    description = (
        f"{topic} — a quick psychology explainer.\n\n"
        f"{entry['truth']}\n\n"
        f"What actually happens in your brain: {entry['mechanism']}\n\n"
        f"Try it today: {entry['action']}\n\n"
        "Mindforge posts one short psychology explainer every day. "
        "Follow so tomorrow's video finds you.\n\n"
        f"{tag_str}\n\n"
        f"#{topic_slug} #shorts"
    )

    timing = _fixed_timing()
    pkg = {
        "date": date_str,
        "channel": "Mindforge",
        "format": "YouTube Short - 9:16, stickman animation",
        "duration_seconds": timing["total_seconds"],
        "timing": timing,
        "topic": topic,
        "truth": entry["truth"],          # spoken narration source (Phase 2)
        "mechanism": entry["mechanism"],  # spoken narration source (Phase 2)
        "titles": [title] + alt_titles[:2],
        "title": title,
        "hook": hook,
        "description": description,
        "tags": tags,
        "hashtags": tag_str,
        "scenes": scenes,
        "capcut_notes": [
            "Canvas: 1080x1920 (9:16). Background: solid black (#000000).",
            "Stick figure: white (#FFFFFF), round stroke caps, ~14px stroke, no face details except expression changes.",
            "No voiceover, no music required — but a soft lo-fi loop under 30% volume is allowed.",
            "One text style set: bold sans (Inter Black / Montserrat ExtraBold), white, 2-3px black outline.",
            "Total text on screen never exceeds 2 blocks at once. Max ~12 words per overlay.",
            "Export: 30fps, H.264, bitrate 12-16 Mbps, under 60 seconds for the Shorts feed.",
        ],
    }
    # Phase 2: dedicated narration lines per scene (backward-compatible field).
    # Lazy import + graceful fallback so the generator still runs without the
    # rendering/voiceover dependencies installed.
    try:
        import narrator
        pkg["narration"] = narrator.build_narration(pkg)
    except Exception:
        pkg["narration"] = []
    # Phase 6A: never accept a package carrying a banned or unaudited claim.
    validate_claims(pkg)
    return pkg, {"topic_index": idx, "mode": mode, "hook_id": hook_id,
                 "source": source}


def build_package(date_str):
    """Backward-compatible wrapper: returns only the content package."""
    pkg, _meta = generate_package(date_str)
    return pkg


def record_generation(state, cmap, hook_bank, date_str, pkg, meta):
    """Persist one generation into state.json + content_map.json + hook_bank.

    All three files keep their public shape: state.json still has exactly
    used_topics / history / topics_by_date, and the uploader metadata is
    derived from the package as before.
    """
    topic = pkg["topic"]

    # A --force regeneration can swap the date to another topic. Unlink the
    # date from every other topic so nothing looks "used" by accident.
    for other, entry in list(cmap["topics"].items()):
        if other == topic or date_str not in entry.get("dates", []):
            continue
        entry["dates"] = [d for d in entry["dates"] if d != date_str]
        if not entry["dates"] and entry.get("status") == "made":
            del cmap["topics"][other]

    entry = cmap["topics"].setdefault(topic, _new_topic_entry("made"))
    if entry.get("status") not in CONTENT_STATUSES:
        entry["status"] = "made"
    if entry["status"] == "skipped":
        entry["status"] = "made"            # it was generated after all
    if meta.get("mode") == "remix" and entry["status"] == "made":
        entry["status"] = "remix"
    if date_str not in entry["dates"]:
        entry["dates"].append(date_str)
    entry["dates"].sort()
    entry["last_generated"] = date_str
    if meta.get("hook_id") and meta["hook_id"] not in entry["hook_ids"]:
        entry["hook_ids"].append(meta["hook_id"])
    cmap["date_index"][date_str] = {
        "topic": topic,
        "hook_id": meta.get("hook_id"),
        "source": meta.get("source") or "phase1",
    }

    # Hook usage: used_dates is the source of truth, counters stay consistent.
    # Removing this date from every hook first makes regeneration idempotent.
    for hook in hook_bank.get("hooks") or []:
        if date_str in hook.get("used_dates", []):
            hook["used_dates"] = [d for d in hook["used_dates"] if d != date_str]
            hook["used_count"] = len(hook["used_dates"])
            hook["last_used"] = (max(hook["used_dates"])
                                 if hook["used_dates"] else None)
    if meta.get("hook_id"):
        for hook in hook_bank.get("hooks") or []:
            if hook.get("id") == meta["hook_id"]:
                hook["used_dates"] = sorted(set(hook.get("used_dates", []) + [date_str]))
                hook["used_count"] = len(hook["used_dates"])
                hook["last_used"] = date_str
                break

    # state.json stays backward compatible (same three keys, same types).
    history = state.get("history", [])
    if date_str not in history:
        history.append(date_str)
    state["history"] = history[-400:]
    state["used_topics"] = list({*state.get("used_topics", []), topic})
    topics_by_date = state.get("topics_by_date", {})
    topics_by_date[date_str] = topic
    state["topics_by_date"] = {
        d: t for d, t in topics_by_date.items() if d in state["history"]}
    return state, cmap, hook_bank


def _wrap(text, short=False):
    """Insert a manual line break for CapCut overlays (text stays exact)."""
    words = text.split()
    limit = 6 if short else 8
    lines, line = [], []
    for w in words:
        line.append(w)
        if len(line) >= limit:
            lines.append(" ".join(line))
            line = []
    if line:
        lines.append(" ".join(line))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------
def render_markdown(pkg):
    s = pkg["scenes"]
    md = f"""# Mindforge — Daily Short ({pkg["date"]})

**Channel:** Mindforge
**Format:** {pkg["format"]}

---

## 🎯 Video Idea

**Topic:** {pkg["topic"]}

**Hook line:** {pkg["hook"]}

---

## 📌 Titles (pick one)

1. **{pkg["titles"][0]}**
2. {pkg["titles"][1]}
3. {pkg["titles"][2]}

---

## 🏷️ Tags / Hashtags

```
{pkg["hashtags"]}
```

---

## 📝 Description (copy-paste ready)

```
{pkg["description"]}
```

---

## 🎬 5-Scene Stickman Script (silent, 60s, 9:16)

"""
    for i, sc in enumerate(s, 1):
        md += f"""### Scene {i} — {sc["role"]} ({sc["time"]}, {sc["duration"]})

**Stickman visual:** {sc["visual"]}

**Text overlay (exact):**
```
{sc["overlay"]}
```
**Overlay style:** {sc["overlay_style"]}

---

"""
    md += "## 🎙️ Narration (Phase 2)\n\n"
    nar = pkg.get("narration") or []
    if nar:
        for i, line in enumerate(nar, 1):
            md += f"**Scene {i}:** {line}\n\n"
    else:
        md += "_Not generated for this package (legacy content)._\n\n"
    md += "## ⚙️ CapCut Notes\n\n"
    for note in pkg["capcut_notes"]:
        md += f"- {note}\n"
    return md


# ---------------------------------------------------------------------------
# Optional LLM upgrade (only if OPENAI_API_KEY is set) — otherwise skipped
# ---------------------------------------------------------------------------
def try_llm_enhance(pkg):
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        return pkg
    try:
        import urllib.request
        draft = json.dumps(pkg, ensure_ascii=False)
        template = load_prompt("script")
        if template and "{{draft}}" in template:
            prompt = fill_prompt(
                template,
                channel="Mindforge",
                niche="psychology / human behavior explainers",
                topic=pkg["topic"],
                draft=draft,
            )
        else:
            # Inline fallback: identical contract to the pre-Phase-1 prompt.
            prompt = (
                "You are the head writer for 'Mindforge', a psychology YouTube Shorts channel. "
                f"Rewrite this 5-scene stickman script about '{pkg['topic']}' so every text overlay is "
                "punchier (max 12 words each) while keeping the same psychological accuracy and scene timing. "
                "Return ONLY valid JSON with the same schema: keys date, channel, format, topic, titles "
                "(3 strings), title, hook, description, tags (list), hashtags, scenes (list of 5 objects with "
                "role, time, duration, visual, overlay, overlay_style), capcut_notes (list). "
                f"Here is the draft:\n{draft}"
            )
        body = json.dumps({
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }).encode()
        req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
        enhanced = json.loads(data["choices"][0]["message"]["content"])
        # basic schema sanity check before trusting it
        if isinstance(enhanced.get("scenes"), list) and len(enhanced["scenes"]) == 5:
            enhanced["date"] = pkg["date"]
            enhanced["channel"] = "Mindforge"
            # Keep local-only fields the LLM contract does not mention.
            for keep in ("narration",):
                if keep in pkg and keep not in enhanced:
                    enhanced[keep] = pkg[keep]
            return enhanced
    except Exception as e:
        print(f"[warn] LLM enhancement failed ({e}); using local engine output.", file=sys.stderr)
    return pkg


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def run_for_date(date_str, force=False):
    """Generate one day's package. Split from main() so tests can pick a date."""
    state = load_state()
    history = state.get("history", [])
    # Skip only when the day's files actually exist (a lost file is regenerated, not skipped)
    if date_str in history and not force and (CONTENT_DIR / f"{date_str}.md").exists():
        print(f"[skip] Content for {date_str} already generated. Use --force to regenerate.")
        return 0

    # If this date was generated before, its old topic is about to be replaced.
    # Un-mark it as "used" first so the topic bank stays accurate. This fixes the
    # bug where a --force regeneration permanently skipped the replaced topic.
    stale_topic = state.get("topics_by_date", {}).get(date_str)
    if stale_topic and stale_topic in state.get("used_topics", []):
        state["used_topics"] = [t for t in state["used_topics"] if t != stale_topic]

    pkg, meta = generate_package(date_str)
    pkg = try_llm_enhance(pkg)
    # The LLM path can rewrite scenes/narration, so re-run the gate before the
    # package is written. A violation aborts the day's output cleanly.
    try:
        validate_claims(pkg)
    except ClaimValidationError as exc:
        print(f"[error] claims validation failed: {exc}", file=sys.stderr)
        return 1

    md_path = CONTENT_DIR / f"{date_str}.md"
    json_path = CONTENT_DIR / f"{date_str}.json"
    md_path.write_text(render_markdown(pkg), encoding="utf-8")
    json_path.write_text(json.dumps(pkg, indent=2, ensure_ascii=False), encoding="utf-8")

    # Phase 1: one durable record per generation across state.json,
    # content_map.json and hook_bank.json. No blind cycle reset any more.
    hook_bank = load_hook_bank()
    cmap = load_content_map(state)
    state, cmap, hook_bank = record_generation(
        state, cmap, hook_bank, date_str, pkg, meta)
    save_state(state)
    save_content_map(cmap)
    save_hook_bank(hook_bank)

    print(f"[ok] {date_str}: {pkg['topic']} ({meta['mode']}, hook {meta.get('hook_id')}, src={meta.get('source')})")
    print(f"     -> {md_path}")
    print(f"     -> {json_path}")
    return 0


def main():
    force = "--force" in sys.argv
    # Use the UTC date so the 06:00 UTC cron always lands on the correct calendar day.
    now = datetime.now(timezone.utc)
    return run_for_date(now.strftime("%Y-%m-%d"), force=force)


if __name__ == "__main__":
    sys.exit(main())
