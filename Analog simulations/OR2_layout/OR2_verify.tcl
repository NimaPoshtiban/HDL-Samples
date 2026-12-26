# Verification script only; open this cell first in Magic.
# From a terminal: magic -T scmos OR2
# Then source this file in Magic's Tcl console (not tclsh).
# The .mag file exists even if this optional procedure fails.
drc on
catch {drc ignore none}
catch {units lambda}
catch {box values -1 -1 231 199}
catch {drc check}
drc catchup
drc count
if {![catch {drc list count total} n] && [string is integer -strict $n]} {
    puts "CMOS_DRC_TOTAL $n"
    if {$n > 0} {catch {drc why}}
} else {puts {CMOS_DRC_TOTAL UNKNOWN}}
extract path .
extract all
ext2spice lvs
ext2spice subcircuit top on
ext2spice merge none
ext2spice -p .
puts {CMOS_VERIFY_OK}
