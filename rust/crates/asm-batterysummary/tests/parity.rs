use asm_base::Value;
use asm_batterysummary::*;

#[test]
fn parity_with_python() {
    let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/batterysummary/testdata/parity.json");
    let cases = Value::loads(&std::fs::read_to_string(p).unwrap()).unwrap();
    let cases = cases.as_list().unwrap();
    assert!(cases.len() > 100);
    for c in cases {
        let status = c.get("status");
        let text = buds_text(status, |section, key| format!("<{section}:{key}>"));
        assert_eq!(text.as_deref(), c.get("text").as_str(), "{}", c.dumps());
        let want = c.get("case");
        let want = want.as_bool().map(i64::from).or(want.as_i64());
        assert_eq!(case_percent(status), want, "{}", c.dumps());
    }
}
