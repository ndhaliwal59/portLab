use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Binding required: constant VERSION
// Binding required: constant STATUS
// Binding required: reexport AddrConversionError
// Binding required: reexport AddrFormatError
// Binding required: reexport NotRegisteredError
// Binding required: reexport ZEROFILL
// Binding required: reexport INET_ATON
// Binding required: reexport INET_PTON
// Binding required: reexport NOHOST
// Binding required: reexport IPAddress
// Binding required: reexport IPNetwork
// Binding required: reexport IPRange
// Binding required: reexport all_matching_cidrs
// Binding required: reexport cidr_abbrev_to_verbose
// Binding required: reexport cidr_exclude
// Binding required: reexport cidr_merge
// Binding required: reexport iprange_to_cidrs
// Binding required: reexport iter_iprange
// Binding required: reexport iter_unique_ips
// Binding required: reexport largest_matching_cidr
// Binding required: reexport smallest_matching_cidr
// Binding required: reexport spanning_cidr
// Binding required: reexport IPSet
// Binding required: reexport IPGlob
// Binding required: reexport cidr_to_glob
// Binding required: reexport glob_to_cidrs
// Binding required: reexport glob_to_iprange
// Binding required: reexport glob_to_iptuple
// Binding required: reexport iprange_to_globs
// Binding required: reexport valid_glob
// Binding required: reexport valid_nmap_range
// Binding required: reexport iter_nmap_range
// Binding required: reexport base85_to_ipv6
// Binding required: reexport ipv6_to_base85
// Binding required: reexport EUI
// Binding required: reexport IAB
// Binding required: reexport OUI
// Binding required: reexport expand_partial_ipv4_address
// Binding required: reexport valid_ipv4
// Binding required: reexport valid_ipv6
// Binding required: reexport ipv6_compact
// Binding required: reexport ipv6_full
// Binding required: reexport ipv6_verbose
// Binding required: reexport mac_eui48
// Binding required: reexport mac_unix
// Binding required: reexport mac_unix_expanded
// Binding required: reexport mac_cisco
// Binding required: reexport mac_bare
// Binding required: reexport mac_pgsql
// Binding required: reexport valid_mac
// Binding required: reexport eui64_base
// Binding required: reexport eui64_unix
// Binding required: reexport eui64_unix_expanded
// Binding required: reexport eui64_cisco
// Binding required: reexport eui64_bare
// Binding required: reexport valid_eui64
// Binding required: reexport SubnetSplitter

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    Ok(())
}
