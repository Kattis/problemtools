"""Checks for a problem package's test data."""

from __future__ import annotations

import collections
import math
from collections.abc import Callable
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from ..context import Context
from ..diagnostics import Diagnostics, pluralize
from ..formatversion import FormatVersion
from ..judge import SubmissionResult, validate_output
from ..metadata import Metadata
from ..model import (
    DEFAULT_CONFIG,
    DEFAULT_GRADER,
    SCORING_ONLY_KEYS,
    EntryKind,
    Files,
    Graders,
    InputValidators,
    OutputValidators,
    TestCase,
    TestDataGroup,
)
from ..run import Program
from .validators import InputValidationCache


def check_testdata(
    testdata: TestDataGroup,
    context: Context,
    metadata: Metadata,
    files: Files,
    graders: Graders,
    input_validators: InputValidators,
    output_validators: OutputValidators,
    format_version: FormatVersion,
    work_dir: Path,
    diag: Diagnostics,
) -> None:
    """Run all checks on a problem's test data."""
    output_validator = output_validators.select(format_version, metadata)

    all_testcases = testdata.get_all_testcases()
    included_testcases = [tc for tc in all_testcases if tc.matches_filter(context.data_filter)]
    ignored_testcases = len(all_testcases) - len(included_testcases)
    group_count = sum(1 for g in testdata.get_all_groups() if not g.is_root)
    msg = f'Checking {pluralize(len(included_testcases), "test case")} in {pluralize(group_count, "test data group")}'
    if ignored_testcases:
        msg += f' (ignoring {pluralize(ignored_testcases, "case")} due to filters)'
    diag.msg(msg)

    has_custom_grader = graders.grader is not None
    has_default_grader = DEFAULT_GRADER.compile(work_dir).success

    if metadata.is_scoring():
        _warn_reject_score(testdata, diag)

        # Whether the selected output validator might emit an arbitrary score via score.txt,
        # making a test case's score unbounded as far as _check_score_range is concerned.
        custom_scoring_possible = (
            not output_validators.uses_default(format_version, metadata) and metadata.is_custom_score_allowed()
        )
        _check_score_range(testdata, custom_scoring_possible, diag)

    input_validation = InputValidationCache(input_validators, work_dir)
    input_validation.precompute(testdata, context)

    _check_group(
        testdata,
        context,
        metadata,
        files,
        has_custom_grader,
        has_default_grader,
        input_validation,
        diag,
    )

    if output_validators.uses_default(format_version, metadata):
        for testcase in included_testcases:
            _check_answer_precision(testcase, diag)

    _check_answers(testdata, context, metadata, output_validator, work_dir, diag)


def _warn_reject_score(testdata: TestDataGroup, diag: Diagnostics) -> None:
    """Warn about reject_score usage."""
    groups = testdata.get_all_groups()

    nonzero_reject = [(g, g.config['reject_score']) for g in groups if g.config['reject_score'] != 0]
    if nonzero_reject:
        example_group, example_score = nonzero_reject[0]
        diag.warning(
            f'{len(nonzero_reject)} testcase group(s) configure a non-zero reject_score (e.g. {example_group} '
            f'has reject_score {example_score:g}); submissions with non-AC final verdict always have score 0, '
            'so this is usually a mistake'
        )


#: Score aggregators for `grading: default`, matching support/default_grader's `score_aggregators`.
#: All are monotonic non-decreasing in each argument, which is what makes _check_score_range below
#: correct: the range of an aggregate over a fixed set of children is the aggregator applied to
#: their lower bounds, and separately to their upper bounds (or, with `on_reject: break`, applied
#: to each prefix of children, since the set the aggregator sees can then vary).
_SCORE_AGGREGATORS: dict[str, Callable[[list[float]], float]] = {
    'sum': sum,
    'avg': lambda scores: sum(scores) / len(scores),
    'min': min,
    'max': max,
}


def _check_score_range(group: TestDataGroup, custom_scoring_possible: bool, diag: Diagnostics) -> tuple[float, float]:
    """Recursively check `group`'s declared score `range` against what can be inferred from its
    grading configuration and test data. Returns group's effective range."""
    children = group.items
    if group.is_root and 'ignore_sample' in group.config['grader_flags'].split():
        children = [child for child in children if not (isinstance(child, TestDataGroup) and child.datadir.name == 'sample')]

    if not children:
        aggregate = (0.0, 0.0)
    elif group.config['grading'] == 'custom':
        # A custom grader can't be reasoned about.
        aggregate = (float('-inf'), float('inf'))
    else:
        child_ranges = []
        for child in children:
            if isinstance(child, TestDataGroup):
                child_ranges.append(_check_score_range(child, custom_scoring_possible, diag))
            elif custom_scoring_possible:
                child_ranges.append((float('-inf'), float('inf')))
            else:
                accept_score, reject_score = group.config['accept_score'], group.config['reject_score']
                child_ranges.append((min(accept_score, reject_score), max(accept_score, reject_score)))

        aggregator_name = 'sum'
        for flag in group.config['grader_flags'].split():
            if flag in _SCORE_AGGREGATORS:
                aggregator_name = flag  # last one wins, matching default_grader
        aggregator = _SCORE_AGGREGATORS[aggregator_name]

        lows = [lo for lo, _hi in child_ranges]
        highs = [hi for _lo, hi in child_ranges]
        if group.config['on_reject'] == 'break':
            # A non-AC child makes submission_judge stop grading the rest of this group (see
            # SubmissionJudge._judge_group), so the aggregator may see any prefix of the children,
            # not just all of them -- e.g. an 'avg' over a shorter prefix has a smaller denominator.
            # This bound may not be realistic (e.g., the max value here is for the case where we
            # have a non-AC child which gets max score)
            aggregate = (
                min(aggregator(lows[:i]) for i in range(1, len(lows) + 1)),
                max(aggregator(highs[:i]) for i in range(1, len(highs) + 1)),
            )
        else:
            aggregate = (aggregator(lows), aggregator(highs))

    score_range = group.config['range']
    try:
        min_score, max_score = list(map(float, score_range.split()))
    except Exception:
        diag.error(f"Invalid format '{score_range}' for range: must be exactly two floats")
        return aggregate

    if min_score > max_score:
        diag.error(f"Invalid score range '{score_range}': minimum score cannot be greater than maximum score")
        return aggregate

    return _warn_score_range(group, (min_score, max_score), aggregate, diag)


def _warn_score_range(
    group: TestDataGroup, declared: tuple[float, float], aggregate: tuple[float, float], diag: Diagnostics
) -> tuple[float, float]:
    """Compare `group`'s declared score range to what its `aggregate` says can actually be achieved,
    warn about any mismatch, and return the effective (declared-trusting) range."""
    min_score, max_score = declared
    agg_min, agg_max = aggregate
    score_range = group.config['range']
    is_default_range = score_range == DEFAULT_CONFIG['range']
    if max_score < agg_min or min_score > agg_max:
        diag.warning(
            f"Declared score range '{score_range}' for {group} doesn't overlap with the computed range "
            f'[{agg_min:g}, {agg_max:g}] at all'
        )
        # We're in a bad state here, unclear what to return. Specified range probably ends up less spammy.
        return (min_score, max_score)
    elif min_score < agg_min or max_score > agg_max:
        if is_default_range:
            diag.warning(
                f'No score range declared for {group}, but a range of [{agg_min:g}, {agg_max:g}] can be '
                f"computed from its grading configuration and test data; consider adding 'range: {agg_min:g} {agg_max:g}'"
            )
        else:
            diag.warning(
                f"Declared score range '{score_range}' for {group} is looser than the computed range "
                f'[{agg_min:g}, {agg_max:g}]; consider tightening it'
            )
    elif group.is_root and is_default_range:
        # The default range -inf, inf basically never makes sense. Encourage tighter even when we can't compute a recommendation
        diag.warning(
            f'No score range declared for {group}, and none could be computed automatically; as '
            'the top-level group, its range is the overall score range for the problem -- consider '
            'declaring one explicitly'
        )
    elif group.is_root and min_score < 0:
        diag.warning(
            f"Declared score range '{score_range}' for {group} has a negative minimum; submissions with "
            'non-AC final verdict always have score 0, so a negative minimum is usually a mistake'
        )

    return (max(agg_min, min_score), min(agg_max, max_score))


def _check_group(
    group: TestDataGroup,
    context: Context,
    metadata: Metadata,
    files: Files,
    has_custom_grader: bool,
    has_default_grader: bool,
    input_validation: InputValidationCache,
    diag: Diagnostics,
) -> None:
    if group.config['grading'] not in ['default', 'custom']:
        diag.error('Invalid grading policy in testdata.yaml')

    if group.config['grading'] == 'custom' and not has_custom_grader:
        diag.fatal(f'{group} has custom grading but no custom graders provided')
    if group.config['grading'] == 'default' and not has_default_grader:
        diag.fatal(f'{group} has default grading but I could not find default grader')

    if group.config['grading'] == 'default' and 'ignore_sample' in group.config['grader_flags'].split():
        if not group.is_root:
            diag.error("'grader_flags: ignore_sample' is specified, but that flag is only allowed at top level")
        elif group.config['on_reject'] == 'break':
            diag.error(
                "'grader_flags: ignore_sample' is specified, but 'on_reject: break' may cause secret data not to be judged"
            )

    for field in group.config:
        if field not in DEFAULT_CONFIG:
            diag.warning(f"Unknown key '{field}' in '{group.datadir / 'testdata.yaml'}'")

    if not metadata.is_scoring():
        for key in SCORING_ONLY_KEYS:
            if group.config.get(key) is not None:
                diag.error(f"Key '{key}' is only applicable for scoring problems, this is a pass-fail problem")

    if group.config['on_reject'] not in ['break', 'continue']:
        diag.error(f"Invalid value '{group.config['on_reject']}' for on_reject policy")

    # Score range validity and tightness are checked by _check_score_range, called once for the
    # whole tree from check_testdata.

    if group.is_root:
        seen_secret = False
        seen_sample = False
        for item in group.items:
            if not isinstance(item, TestDataGroup):
                diag.error("Can't have individual test data files at top level")
            else:
                name = item.datadir.name
                if name == 'secret':
                    seen_secret = True
                elif name == 'sample':
                    seen_sample = True
                else:
                    diag.error('Test data at top level can only have the groups sample and secret')
                    diag.debug(str(group.items))
        if not seen_secret:
            diag.error('No secret data provided')
        if not seen_sample:
            diag.warning('No sample data provided')

        hashes: dict[bytes, list[Path]] = collections.defaultdict(list)
        for testcase in group.get_all_testcases():
            if testcase.infile.is_symlink():
                continue
            hashes[testcase.input_sha256].append(testcase.infile.relative_to(files.root))
        for identical in hashes.values():
            if len(identical) > 1:
                diag.warning(
                    f'Identical input files: {", ".join(str(path) for path in identical)}. If this is intentional, use symlinks.'
                )

    for path in files.listdir(group.datadir, EntryKind.FILE):
        if path.suffix == '.in' and not files.is_file(path.with_suffix('.ans')):
            diag.error(f"No matching answer file for input '{path.relative_to(files.root)}'")
        elif path.suffix == '.ans' and not files.is_file(path.with_suffix('.in')):
            diag.error(f"No matching input file for answer '{path.relative_to(files.root)}'")

    subgroup_names = {subgroup.path.name for subgroup in group.get_subgroups()}
    for testcase in group.get_testcases():
        if testcase.path.name in subgroup_names:
            diag.error(f"Test case '{testcase.path}' has the same name as a test data group")

    if not group.get_subgroups() and not group.get_testcases():
        group_dir = group.datadir.relative_to(files.root)
        if group.datadir.name != 'sample':
            diag.error(f'Testcase group {group_dir} exists, but does not contain any testcases')
        else:
            if not (
                (metadata.is_interactive() or metadata.is_multi_pass())
                and any(path.suffix == '.interaction' for path in files.listdir(group.datadir, EntryKind.FILE))
            ):
                diag.warning(f'Sample testcase group {group_dir} exists, but does not contain any testcases')

    last_testgroup_name = ''
    for subgroup in group.get_subgroups():
        name = str(subgroup.datadir.relative_to(files.root))
        if _natural_sort_le(name, last_testgroup_name):
            diag.warning(f"Test data group '{last_testgroup_name}' will be ordered before '{name}'; consider zero-padding")
        last_testgroup_name = name

    for child in group.items:
        if not child.matches_filter(context.data_filter):
            continue
        if isinstance(child, TestDataGroup):
            _check_group(
                child,
                context,
                metadata,
                files,
                has_custom_grader,
                has_default_grader,
                input_validation,
                diag,
            )
        else:
            _check_testcase(child, metadata, input_validation, diag)


def _natural_sort_le(a: str, b: str) -> bool:
    """Whether a <= b according to a natural sorting where numeric components are compactified,
    so that e.g. "a" < "a1" < "a2" < "a10" = "a010" < "a10a"."""
    a += '\0'
    b += '\0'
    i = j = 0

    def parse_num(s: str, i: int) -> tuple[int, int]:
        ret = 0
        while ord('0') <= ord(s[i]) <= ord('9'):
            ret = ret * 10 + ord(s[i]) - ord('0')
            i += 1
        return ret, i

    while i < len(a) and j < len(b):
        if ord('0') <= ord(a[i]) <= ord('9') and ord('0') <= ord(b[j]) <= ord('9'):
            anum, i = parse_num(a, i)
            bnum, j = parse_num(b, j)
            if anum == bnum:
                continue
            return anum < bnum
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        return a[i] < b[j]
    return True


def _check_testcase(
    testcase: TestCase,
    metadata: Metadata,
    input_validation: InputValidationCache,
    diag: Diagnostics,
) -> None:
    _check_newlines(testcase.infile, diag)
    _check_newlines(testcase.ansfile, diag)
    _check_size_limits(testcase.infile, diag)
    _check_size_limits(testcase.ansfile, diag)
    input_validation.check(testcase, diag)
    anssize = testcase.ansfile.stat().st_size / 1024.0 / 1024.0
    outputlim = metadata.limits.output
    if anssize > outputlim:
        diag.error(
            f'Answer file ({anssize:.1f} MiB) is larger than output limit ({outputlim} MiB), you need to increase output limit'
        )
    elif 2 * anssize > outputlim:
        diag.warning(
            f'Answer file ({anssize:.1f} MiB) is within 50% of output limit ({outputlim} MiB), you might want to increase output limit'
        )


def _check_answer_precision(testcase: TestCase, diag: Diagnostics) -> None:
    """Warn once per answer when even the nearest double misses the absolute tolerance."""
    flags = testcase.output_validator_flags
    if 'float_relative_tolerance' in flags or 'float_tolerance' in flags:
        return
    try:
        tolerance = Decimal(flags[flags.index('float_absolute_tolerance') + 1])
    except (ValueError, IndexError, InvalidOperation):
        return  # Invalid flags are diagnosed by the validator.
    if not tolerance.is_finite() or tolerance < 0:
        return

    with testcase.ansfile.open('rb') as answer, localcontext() as context:
        for line_number, line in enumerate(answer, 1):
            for token in line.split():
                if b'_' in token:
                    continue  # Python accepts digit separators, the default validator does not.
                try:
                    nearest = float(token)
                    if not math.isfinite(nearest):
                        continue
                    exact = Decimal(token.decode('ascii'))
                except (ValueError, InvalidOperation):
                    continue
                # Preserve all digits of the decimal answer and the exact binary64
                # value (which can have up to 1074 fractional decimal places).
                context.prec = len(token) + 1074
                if abs(exact - Decimal.from_float(nearest)) > tolerance:
                    diag.warning(
                        f'{testcase}, answer line {line_number}: the nearest double to {exact} '
                        f'is outside the absolute tolerance {tolerance}. Consider a relative tolerance.'
                    )
                    return


def _check_answers(
    testdata: TestDataGroup,
    context: Context,
    metadata: Metadata,
    output_validator: Program,
    work_dir: Path,
    diag: Diagnostics,
) -> None:
    """Run the output validator on every judge answer file, checking that it is accepted."""
    if metadata.is_interactive() or metadata.is_multi_pass():
        return

    compile_result = output_validator.compile(work_dir)
    executable = compile_result.executable
    if executable is None:
        diag.error(f'Compile error for output validator {output_validator}', compile_result.errmsg)
        return

    testcases = [tc for tc in testdata.get_all_testcases() if tc.matches_filter(context.data_filter)]
    sample = [tc for tc in testcases if tc.is_in_sample_group()]
    secret = [tc for tc in testcases if not tc.is_in_sample_group()]

    def validate(testcase: TestCase) -> SubmissionResult:
        return validate_output(
            testcase=testcase,
            submission_output=testcase.ansfile,
            output_validator=executable,
            metadata=metadata,
            base_dir=work_dir,
            diag=diag,
        )

    for testcase in sample:
        val_res = validate(testcase)
        if val_res.verdict != 'AC':
            diag.error(f'judge answer file got {val_res} on testcase {testcase.path}')

    results = [(testcase, validate(testcase)) for testcase in secret]
    for testcase, val_res in results:
        if val_res.verdict == 'JE':
            diag.error(f'judge answer file got {val_res} on testcase {testcase.path}')

    if rejected := [testcase for testcase, val_res in results if val_res.verdict != 'AC']:
        if any(val_res.verdict == 'AC' for _, val_res in results):
            diag.warning(
                f'judge answer file was not accepted by the output validator on {len(rejected)}/{len(secret)} secret '
                f'testcases (e.g. testcase {rejected[0].path}); this is fine if the answer files intentionally use a '
                'different format than what is expected from submissions, but is suspicious when only some of them do'
            )
        else:
            diag.info(
                f'judge answer file was not accepted by the output validator on any of the {len(secret)} secret '
                'testcases; this is fine if the answer files intentionally use a different format than what is '
                'expected from submissions'
            )


def _check_newlines(filename: Path, diag: Diagnostics) -> None:
    rawdata = filename.read_bytes()
    try:
        data = rawdata.decode('utf-8', 'strict')
    except UnicodeDecodeError:
        diag.warning(f'The file {filename} could not be decoded as utf-8')
        return
    if data.find('\r') != -1:
        diag.warning(f'The file {filename} contains non-standard line breaks.')
    if len(data) > 0 and data[-1] != '\n':
        diag.warning(f"The file {filename} does not end with '\\n'.")


def _check_size_limits(filename: Path, diag: Diagnostics) -> None:
    filesize = filename.stat().st_size / 1024.0 / 1024.0
    if filesize > 1000:
        diag.error(f'The file {filename} ({filesize:.1f} MiB) is larger than 1000 MiB and can not be installed.')
    elif filesize > 100:
        diag.warning(
            f'The file {filename} ({filesize:.1f} MiB) is larger than 100 MiB. This may cause performance issues and is not recommended.'
        )
