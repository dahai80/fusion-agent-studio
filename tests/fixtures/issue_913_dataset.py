from __future__ import annotations

import json
from pathlib import Path


def make_case(case_id, domain, question, answer, subquestions, documents, evidence, distractors):
    return {
        "case_id": case_id,
        "domain": domain,
        "question": question,
        "answer": answer,
        "hop_count": len(subquestions),
        "subquestions": subquestions,
        "documents": documents,
        "evidence_doc_ids": evidence,
        "distractor_doc_ids": distractors,
    }


def doc(case_id, doc_id, title, snippet, aliases, channels, year=2024):
    return {
        "doc_id": doc_id,
        "title": title,
        "snippet": snippet,
        "aliases": aliases,
        "channels": channels,
        "authors": "Fixture Research Group",
        "year": year,
        "venue": "Journal of Multi-Hop Systems",
        "url": f"https://research.example/{case_id}/{doc_id}",
    }


def build_cases():
    cases = []
    cases.append(
        make_case(
            "mh001",
            "machine-learning",
            "Which scheduler family reduced cold-start latency in the inference stack derived from Atlas, and by how much?",
            "Helix scheduler reduced cold-start latency by 37 percent.",
            [
                "Which inference runtime was derived from Atlas?",
                "Which scheduler did the Nimbus runtime adopt?",
                "What cold-start reduction did Helix report?",
            ],
            [
                doc(
                    "mh001",
                    "atlas",
                    "Atlas Lineage in Serving Systems",
                    "The Nimbus runtime was derived from the Atlas inference stack.",
                    ["atlas", "nimbus", "runtime"],
                    ["academic"],
                ),
                doc(
                    "mh001",
                    "nimbus",
                    "Nimbus Scheduler Design",
                    "Nimbus adopted the Helix scheduler for distributed inference.",
                    ["nimbus", "helix", "scheduler"],
                    ["academic", "web"],
                ),
                doc(
                    "mh001",
                    "helix",
                    "Helix Cold-Start Evaluation",
                    "Helix reduced cold-start latency by 37 percent on Nimbus workloads.",
                    ["helix", "cold-start", "37"],
                    ["academic", "web"],
                ),
                doc(
                    "mh001",
                    "atlas-risk",
                    "Atlas Scaling Risks",
                    "Atlas reports batching risks without a scheduler cold-start measurement.",
                    ["atlas", "scheduler", "cold-start"],
                    ["academic"],
                ),
                doc(
                    "mh001",
                    "other",
                    "Helios Queue Benchmarks",
                    "Helios improved queue throughput by 12 percent, unrelated to Nimbus.",
                    ["helios", "scheduler", "latency"],
                    ["web"],
                ),
            ],
            ["atlas", "nimbus", "helix"],
            ["atlas-risk", "other"],
        )
    )
    cases.append(
        make_case(
            "mh002",
            "climate",
            "What flood-threshold change was measured in the basin containing the city whose water utility adopted Sierra sensors?",
            "Meridian basin flood threshold fell by 18 centimeters.",
            [
                "Which city utility adopted Sierra sensors?",
                "Which basin contains Bellwether city?",
                "What flood-threshold change was measured in the Meridian basin?",
            ],
            [
                doc(
                    "mh002",
                    "sierra",
                    "Sierra Municipal Sensor Deployment",
                    "Bellwether city water utility adopted Sierra sensors.",
                    ["sierra", "bellwether", "utility"],
                    ["web"],
                ),
                doc(
                    "mh002",
                    "bellwether",
                    "Bellwether Hydrological Boundary",
                    "Bellwether lies within the Meridian river basin.",
                    ["bellwether", "meridian", "basin"],
                    ["academic", "web"],
                ),
                doc(
                    "mh002",
                    "meridian",
                    "Meridian Flood Threshold Study",
                    "The Meridian basin flood threshold fell by 18 centimeters after wetland loss.",
                    ["meridian", "flood", "18"],
                    ["academic"],
                ),
                doc(
                    "mh002",
                    "sensor-cost",
                    "Sierra Sensor Costs",
                    "Sierra sensors cut maintenance cost by 9 percent.",
                    ["sierra", "sensors", "cost"],
                    ["web"],
                ),
                doc(
                    "mh002",
                    "wrong-basin",
                    "Meridian Air Quality",
                    "Meridian air monitoring found a 4 percent ozone change, not flooding.",
                    ["meridian", "threshold", "18"],
                    ["academic"],
                ),
            ],
            ["sierra", "bellwether", "meridian"],
            ["sensor-cost", "wrong-basin"],
        )
    )
    cases.append(
        make_case(
            "mh003",
            "biology",
            "Which compound restored growth in the crop carrying the resistance allele first mapped in the Larch cultivar?",
            "Compound K27 restored growth by 22 percent in Ember wheat.",
            [
                "Which resistance allele was first mapped in Larch?",
                "Which crop cultivar carries the R8 allele?",
                "Which compound restored growth in Ember wheat and by how much?",
            ],
            [
                doc(
                    "mh003",
                    "larch",
                    "Larch Resistance Mapping",
                    "The R8 resistance allele was first mapped in the Larch cultivar.",
                    ["larch", "r8", "allele"],
                    ["academic"],
                ),
                doc(
                    "mh003",
                    "ember",
                    "Ember Wheat Genotyping",
                    "Ember wheat carries the R8 allele but shows growth suppression.",
                    ["ember", "r8", "wheat"],
                    ["academic", "web"],
                ),
                doc(
                    "mh003",
                    "k27",
                    "K27 Growth Rescue Trial",
                    "Compound K27 restored growth by 22 percent in Ember wheat.",
                    ["k27", "ember", "22"],
                    ["academic"],
                ),
                doc(
                    "mh003",
                    "larch-yield",
                    "Larch Yield Survey",
                    "Larch yield increased 5 percent under irrigation, unrelated to K27.",
                    ["larch", "growth", "compound"],
                    ["web"],
                ),
                doc(
                    "mh003",
                    "k19",
                    "K19 Control Experiment",
                    "K19 restored growth by 3 percent in a different cultivar.",
                    ["k19", "ember", "growth"],
                    ["academic"],
                ),
            ],
            ["larch", "ember", "k27"],
            ["larch-yield", "k19"],
        )
    )
    cases.append(
        make_case(
            "mh004",
            "computer-systems",
            "How much storage overhead remained after the cache format chosen by the team behind the Quill datastore?",
            "PackedRow format retained 11 percent storage overhead.",
            [
                "Which team created the Quill datastore?",
                "Which cache format did the Northstar team choose?",
                "What storage overhead did PackedRow retain?",
            ],
            [
                doc(
                    "mh004",
                    "quill",
                    "Quill Datastore Authorship",
                    "The Northstar team created the Quill datastore.",
                    ["quill", "northstar", "datastore"],
                    ["academic", "web"],
                ),
                doc(
                    "mh004",
                    "northstar",
                    "Northstar Cache Format Selection",
                    "The Northstar team chose PackedRow for its shared cache format.",
                    ["northstar", "packedrow", "cache"],
                    ["web"],
                ),
                doc(
                    "mh004",
                    "packedrow",
                    "PackedRow Storage Evaluation",
                    "PackedRow retained 11 percent storage overhead after compaction.",
                    ["packedrow", "storage", "11"],
                    ["academic"],
                ),
                doc(
                    "mh004",
                    "quill-latency",
                    "Quill Read Latency",
                    "Quill reduced read latency by 8 percent with an unrelated index.",
                    ["quill", "cache", "overhead"],
                    ["academic"],
                ),
                doc(
                    "mh004",
                    "packedcol",
                    "PackedCol Compression",
                    "PackedCol retained 19 percent overhead in another system.",
                    ["packedcol", "storage", "11"],
                    ["web"],
                ),
            ],
            ["quill", "northstar", "packedrow"],
            ["quill-latency", "packedcol"],
        )
    )
    cases.append(
        make_case(
            "mh005",
            "materials",
            "What tensile-strength gain was reported for the coating applied to the alloy used in the Kestrel turbine?",
            "Ceramide coating increased tensile strength by 14 percent.",
            [
                "Which alloy is used in the Kestrel turbine?",
                "Which coating was applied to the M42 alloy?",
                "What tensile-strength gain did Ceramide report?",
            ],
            [
                doc(
                    "mh005",
                    "kestrel",
                    "Kestrel Turbine Material Specification",
                    "The Kestrel turbine uses the M42 alloy in its rotor.",
                    ["kestrel", "m42", "alloy"],
                    ["web"],
                ),
                doc(
                    "mh005",
                    "m42",
                    "M42 Surface Treatment Study",
                    "Researchers applied the Ceramide coating to M42 alloy samples.",
                    ["m42", "ceramide", "coating"],
                    ["academic"],
                ),
                doc(
                    "mh005",
                    "ceramide",
                    "Ceramide Mechanical Results",
                    "Ceramide increased tensile strength by 14 percent on coated M42.",
                    ["ceramide", "tensile", "14"],
                    ["academic", "web"],
                ),
                doc(
                    "mh005",
                    "kestrel-noise",
                    "Kestrel Acoustic Test",
                    "Kestrel lowered acoustic emissions by 6 decibels.",
                    ["kestrel", "coating", "strength"],
                    ["web"],
                ),
                doc(
                    "mh005",
                    "ceraglass",
                    "Ceraglass Strength Study",
                    "Ceraglass increased flexural strength by 10 percent on glass.",
                    ["ceraglass", "tensile", "14"],
                    ["academic"],
                ),
            ],
            ["kestrel", "m42", "ceramide"],
            ["kestrel-noise", "ceraglass"],
        )
    )
    cases.append(
        make_case(
            "mh006",
            "public-health",
            "Which intervention lowered readmissions in hospitals using the triage model validated at Saint Aurelia?",
            "The BridgeCall intervention lowered readmissions by 16 percent.",
            [
                "Which triage model was validated at Saint Aurelia?",
                "Which hospital network uses the T3 triage model?",
                "Which intervention lowered readmissions at Harbor Health and by how much?",
            ],
            [
                doc(
                    "mh006",
                    "aurelia",
                    "Saint Aurelia Triage Validation",
                    "The T3 triage model was validated at Saint Aurelia hospital.",
                    ["aurelia", "t3", "triage"],
                    ["academic"],
                ),
                doc(
                    "mh006",
                    "harbor",
                    "Harbor Health Triage Operations",
                    "Harbor Health uses the T3 triage model across its network.",
                    ["harbor", "t3", "hospital"],
                    ["web"],
                ),
                doc(
                    "mh006",
                    "bridgecall",
                    "BridgeCall Readmission Trial",
                    "BridgeCall lowered readmissions by 16 percent at Harbor Health.",
                    ["bridgecall", "harbor", "16"],
                    ["academic", "web"],
                ),
                doc(
                    "mh006",
                    "t3-cost",
                    "T3 Cost Analysis",
                    "T3 reduced triage time by 7 minutes without measuring readmissions.",
                    ["t3", "intervention", "readmissions"],
                    ["academic"],
                ),
                doc(
                    "mh006",
                    "homevisit",
                    "HomeVisit Program",
                    "HomeVisit lowered readmissions by 5 percent at another hospital.",
                    ["homevisit", "harbor", "readmissions"],
                    ["web"],
                ),
            ],
            ["aurelia", "harbor", "bridgecall"],
            ["t3-cost", "homevisit"],
        )
    )
    cases.append(
        make_case(
            "mh007",
            "machine-learning",
            "Which optimizer matched the validation score of the method introduced in the Mosaic paper, and what score did both reach?",
            "StableStep matched Mosaic at 91.2 percent validation accuracy.",
            [
                "Which training method was introduced in Mosaic?",
                "Which optimizer was compared with the Echo method?",
                "What validation score did StableStep and Echo reach?",
            ],
            [
                doc(
                    "mh007",
                    "mosaic",
                    "Mosaic Training Method",
                    "Mosaic introduced the Echo method for robust model training.",
                    ["mosaic", "echo", "method"],
                    ["academic"],
                ),
                doc(
                    "mh007",
                    "echo",
                    "Echo Optimizer Comparison",
                    "The Echo method was compared with the StableStep optimizer.",
                    ["echo", "stablestep", "optimizer"],
                    ["academic", "web"],
                ),
                doc(
                    "mh007",
                    "stablestep",
                    "StableStep Validation Results",
                    "StableStep and Echo both reached 91.2 percent validation accuracy.",
                    ["stablestep", "echo", "91.2"],
                    ["academic"],
                ),
                doc(
                    "mh007",
                    "mosaic-data",
                    "Mosaic Dataset Card",
                    "Mosaic uses 40000 examples, with no optimizer comparison.",
                    ["mosaic", "optimizer", "validation"],
                    ["web"],
                ),
                doc(
                    "mh007",
                    "faststep",
                    "FastStep Convergence",
                    "FastStep reached 88.4 percent validation accuracy.",
                    ["faststep", "stablestep", "validation"],
                    ["academic"],
                ),
            ],
            ["mosaic", "echo", "stablestep"],
            ["mosaic-data", "faststep"],
        )
    )
    cases.append(
        make_case(
            "mh008",
            "energy",
            "What round-trip efficiency was achieved by the battery chemistry deployed at the station served by the North Cable project?",
            "The IronFlow battery achieved 82 percent round-trip efficiency.",
            [
                "Which station is served by North Cable?",
                "Which battery chemistry was deployed at Harbor station?",
                "What round-trip efficiency did IronFlow achieve?",
            ],
            [
                doc(
                    "mh008",
                    "cable",
                    "North Cable Grid Connection",
                    "North Cable serves the Harbor energy storage station.",
                    ["north", "cable", "harbor"],
                    ["web"],
                ),
                doc(
                    "mh008",
                    "harbor",
                    "Harbor Station Chemistry Selection",
                    "Harbor station deployed the IronFlow battery chemistry.",
                    ["harbor", "ironflow", "battery"],
                    ["academic", "web"],
                ),
                doc(
                    "mh008",
                    "ironflow",
                    "IronFlow Efficiency Benchmark",
                    "IronFlow achieved 82 percent round-trip efficiency at Harbor.",
                    ["ironflow", "efficiency", "82"],
                    ["academic"],
                ),
                doc(
                    "mh008",
                    "cable-capacity",
                    "North Cable Capacity",
                    "North Cable carries 500 megawatts, not battery efficiency.",
                    ["north", "cable", "battery"],
                    ["web"],
                ),
                doc(
                    "mh008",
                    "zincflow",
                    "ZincFlow Storage Results",
                    "ZincFlow achieved 76 percent round-trip efficiency.",
                    ["zincflow", "ironflow", "efficiency"],
                    ["academic"],
                ),
            ],
            ["cable", "harbor", "ironflow"],
            ["cable-capacity", "zincflow"],
        )
    )
    cases.append(
        make_case(
            "mh009",
            "cybersecurity",
            "Which mitigation stopped the attack class affecting the protocol implemented by the Juniper gateway?",
            "Nonce pinning stopped replay attacks with a 99 percent block rate.",
            [
                "Which protocol is implemented by the Juniper gateway?",
                "Which attack class affects the S4 protocol?",
                "Which mitigation stopped replay attacks and at what rate?",
            ],
            [
                doc(
                    "mh009",
                    "juniper",
                    "Juniper Gateway Protocol Support",
                    "The Juniper gateway implements the S4 protocol.",
                    ["juniper", "s4", "protocol"],
                    ["web"],
                ),
                doc(
                    "mh009",
                    "s4",
                    "S4 Protocol Threat Analysis",
                    "The S4 protocol is vulnerable to replay attacks.",
                    ["s4", "replay", "attack"],
                    ["academic"],
                ),
                doc(
                    "mh009",
                    "nonce",
                    "Nonce Pinning Defense Evaluation",
                    "Nonce pinning stopped replay attacks with a 99 percent block rate.",
                    ["nonce", "replay", "99"],
                    ["academic", "web"],
                ),
                doc(
                    "mh009",
                    "juniper-speed",
                    "Juniper Throughput Report",
                    "Juniper reached 20 gigabits throughput without security tests.",
                    ["juniper", "attack", "mitigation"],
                    ["web"],
                ),
                doc(
                    "mh009",
                    "timestamp",
                    "Timestamp Defense",
                    "Timestamps stopped 71 percent of replay attempts in a different protocol.",
                    ["timestamp", "replay", "mitigation"],
                    ["academic"],
                ),
            ],
            ["juniper", "s4", "nonce"],
            ["juniper-speed", "timestamp"],
        )
    )
    cases.append(
        make_case(
            "mh010",
            "economics",
            "What employment change followed the subsidy adopted by the region containing the Port Lumen industrial zone?",
            "The R2 subsidy increased employment by 6.5 percent in Westreach.",
            [
                "Which region contains Port Lumen?",
                "Which subsidy did Westreach adopt?",
                "What employment change followed the R2 subsidy?",
            ],
            [
                doc(
                    "mh010",
                    "lumen",
                    "Port Lumen Administrative Boundary",
                    "Port Lumen industrial zone is located in Westreach region.",
                    ["lumen", "westreach", "region"],
                    ["web"],
                ),
                doc(
                    "mh010",
                    "westreach",
                    "Westreach Industrial Policy",
                    "Westreach adopted the R2 employment subsidy.",
                    ["westreach", "r2", "subsidy"],
                    ["academic", "web"],
                ),
                doc(
                    "mh010",
                    "r2",
                    "R2 Subsidy Employment Estimate",
                    "The R2 subsidy increased employment by 6.5 percent in Westreach.",
                    ["r2", "employment", "6.5"],
                    ["academic"],
                ),
                doc(
                    "mh010",
                    "lumen-trade",
                    "Port Lumen Trade Volume",
                    "Port Lumen trade volume rose 8 percent, unrelated to subsidies.",
                    ["lumen", "employment", "subsidy"],
                    ["web"],
                ),
                doc(
                    "mh010",
                    "r3",
                    "R3 Tax Credit Evaluation",
                    "The R3 tax credit increased employment by 2 percent elsewhere.",
                    ["r3", "employment", "6.5"],
                    ["academic"],
                ),
            ],
            ["lumen", "westreach", "r2"],
            ["lumen-trade", "r3"],
        )
    )
    cases.append(
        make_case(
            "mh011",
            "robotics",
            "What localization error was measured for the sensor suite installed on the robot built by the Aster laboratory?",
            "The LidarVision suite measured 4.2 centimeters localization error.",
            [
                "Which robot was built by Aster laboratory?",
                "Which sensor suite is installed on the Rove robot?",
                "What localization error did LidarVision measure?",
            ],
            [
                doc(
                    "mh011",
                    "aster",
                    "Aster Laboratory Robot Platform",
                    "Aster laboratory built the Rove robot.",
                    ["aster", "rove", "robot"],
                    ["web"],
                ),
                doc(
                    "mh011",
                    "rove",
                    "Rove Sensor Integration",
                    "The Rove robot carries the LidarVision sensor suite.",
                    ["rove", "lidarvision", "sensor"],
                    ["academic", "web"],
                ),
                doc(
                    "mh011",
                    "lidarvision",
                    "LidarVision Localization Benchmark",
                    "LidarVision measured 4.2 centimeters localization error on Rove.",
                    ["lidarvision", "localization", "4.2"],
                    ["academic"],
                ),
                doc(
                    "mh011",
                    "aster-arm",
                    "Aster Manipulator Study",
                    "Aster improved arm accuracy by 3 percent without localization tests.",
                    ["aster", "sensor", "localization"],
                    ["academic"],
                ),
                doc(
                    "mh011",
                    "sonarvision",
                    "SonarVision Indoor Test",
                    "SonarVision measured 9.8 centimeters localization error.",
                    ["sonarvision", "localization", "4.2"],
                    ["web"],
                ),
            ],
            ["aster", "rove", "lidarvision"],
            ["aster-arm", "sonarvision"],
        )
    )
    cases.append(
        make_case(
            "mh012",
            "linguistics",
            "Which annotation guideline resolved the ambiguity identified in the corpus used to train the Babel-7 parser?",
            "The G9 guideline resolved 84 percent of scope ambiguities.",
            [
                "Which corpus trained the Babel-7 parser?",
                "Which ambiguity was identified in the ScopeBank corpus?",
                "Which guideline resolved scope ambiguity and at what rate?",
            ],
            [
                doc(
                    "mh012",
                    "babel",
                    "Babel-7 Parser Training Data",
                    "The Babel-7 parser was trained on the ScopeBank corpus.",
                    ["babel", "scopebank", "corpus"],
                    ["academic"],
                ),
                doc(
                    "mh012",
                    "scopebank",
                    "ScopeBank Error Analysis",
                    "ScopeBank annotations contain scope ambiguity in nested clauses.",
                    ["scopebank", "scope", "ambiguity"],
                    ["academic", "web"],
                ),
                doc(
                    "mh012",
                    "g9",
                    "G9 Annotation Guideline Study",
                    "The G9 guideline resolved 84 percent of scope ambiguities.",
                    ["g9", "scope", "84"],
                    ["academic"],
                ),
                doc(
                    "mh012",
                    "babel-speed",
                    "Babel-7 Parsing Speed",
                    "Babel-7 parses 120 sentences per second.",
                    ["babel", "ambiguity", "guideline"],
                    ["web"],
                ),
                doc(
                    "mh012",
                    "g8",
                    "G8 Coreference Guideline",
                    "G8 resolved 70 percent of coreference ambiguities, not scope.",
                    ["g8", "ambiguity", "84"],
                    ["academic"],
                ),
            ],
            ["babel", "scopebank", "g9"],
            ["babel-speed", "g8"],
        )
    )
    cases.append(
        make_case(
            "mh013",
            "machine-learning",
            "Which retrieval index supported the knowledge base used by the assistant evaluated on the Lantern benchmark?",
            "HNSW supported the Cobalt knowledge base with 95 percent recall.",
            [
                "Which assistant was evaluated on Lantern?",
                "Which knowledge base does the Sage assistant use?",
                "Which retrieval index supports Cobalt and what recall did it reach?",
            ],
            [
                doc(
                    "mh013",
                    "lantern",
                    "Lantern Assistant Evaluation",
                    "The Sage assistant was evaluated on the Lantern benchmark.",
                    ["lantern", "sage", "assistant"],
                    ["academic"],
                ),
                doc(
                    "mh013",
                    "sage",
                    "Sage Knowledge Architecture",
                    "The Sage assistant uses the Cobalt knowledge base.",
                    ["sage", "cobalt", "knowledge"],
                    ["web"],
                ),
                doc(
                    "mh013",
                    "cobalt",
                    "Cobalt Retrieval Index Study",
                    "Cobalt uses HNSW and reached 95 percent recall.",
                    ["cobalt", "hnsw", "95"],
                    ["academic", "web"],
                ),
                doc(
                    "mh013",
                    "lantern-score",
                    "Lantern Scoring Rules",
                    "Lantern assigns 3 points per correct answer.",
                    ["lantern", "retrieval", "recall"],
                    ["academic"],
                ),
                doc(
                    "mh013",
                    "flat",
                    "Flat Index Baseline",
                    "The Flat index reached 81 percent recall on another corpus.",
                    ["flat", "cobalt", "recall"],
                    ["web"],
                ),
            ],
            ["lantern", "sage", "cobalt"],
            ["lantern-score", "flat"],
        )
    )
    cases.append(
        make_case(
            "mh014",
            "climate",
            "What yield effect was measured for the irrigation method used in the district downstream of the Grey Dam?",
            "Pulse irrigation increased millet yield by 13 percent in Sunfield.",
            [
                "Which district is downstream of Grey Dam?",
                "Which irrigation method is used in Sunfield?",
                "What yield effect did pulse irrigation have on millet?",
            ],
            [
                doc(
                    "mh014",
                    "dam",
                    "Grey Dam Downstream Map",
                    "Sunfield district lies downstream of Grey Dam.",
                    ["grey", "dam", "sunfield"],
                    ["web"],
                ),
                doc(
                    "mh014",
                    "sunfield",
                    "Sunfield Irrigation Practice",
                    "Sunfield farms use pulse irrigation for millet.",
                    ["sunfield", "pulse", "irrigation"],
                    ["academic", "web"],
                ),
                doc(
                    "mh014",
                    "pulse",
                    "Pulse Irrigation Yield Trial",
                    "Pulse irrigation increased millet yield by 13 percent in Sunfield.",
                    ["pulse", "millet", "13"],
                    ["academic"],
                ),
                doc(
                    "mh014",
                    "dam-level",
                    "Grey Dam Water Level",
                    "Grey Dam storage fell 5 percent without crop measurements.",
                    ["grey", "dam", "irrigation"],
                    ["web"],
                ),
                doc(
                    "mh014",
                    "drip",
                    "Drip Irrigation Comparison",
                    "Drip irrigation increased rice yield by 9 percent.",
                    ["drip", "irrigation", "13"],
                    ["academic"],
                ),
            ],
            ["dam", "sunfield", "pulse"],
            ["dam-level", "drip"],
        )
    )
    cases.append(
        make_case(
            "mh015",
            "biology",
            "Which protein regulated the pathway activated by the compound identified in the Blue Moss extract?",
            "Protein P17 regulated the N2 pathway and increased signaling by 28 percent.",
            [
                "Which compound was identified in Blue Moss extract?",
                "Which pathway does the B3 compound activate?",
                "Which protein regulates the N2 pathway and what signaling change resulted?",
            ],
            [
                doc(
                    "mh015",
                    "moss",
                    "Blue Moss Chemical Analysis",
                    "Blue Moss extract contains the B3 compound.",
                    ["blue", "moss", "b3"],
                    ["academic"],
                ),
                doc(
                    "mh015",
                    "b3",
                    "B3 Pathway Activation",
                    "The B3 compound activates the N2 signaling pathway.",
                    ["b3", "n2", "pathway"],
                    ["academic", "web"],
                ),
                doc(
                    "mh015",
                    "p17",
                    "P17 Pathway Regulation",
                    "Protein P17 regulates N2 and increased signaling by 28 percent.",
                    ["p17", "n2", "28"],
                    ["academic"],
                ),
                doc(
                    "mh015",
                    "moss-growth",
                    "Blue Moss Growth Survey",
                    "Blue Moss grows 6 millimeters per month.",
                    ["blue", "moss", "pathway"],
                    ["web"],
                ),
                doc(
                    "mh015",
                    "p12",
                    "P12 Signaling Study",
                    "Protein P12 regulates N4 with a 10 percent change.",
                    ["p12", "pathway", "28"],
                    ["academic"],
                ),
            ],
            ["moss", "b3", "p17"],
            ["moss-growth", "p12"],
        )
    )
    cases.append(
        make_case(
            "mh016",
            "computer-systems",
            "What tail-latency improvement resulted from the scheduler used by the database fork maintained by the Cobalt group?",
            "FairQueue reduced tail latency by 31 percent in QuasarDB.",
            [
                "Which database fork is maintained by Cobalt group?",
                "Which scheduler does QuasarDB use?",
                "What tail-latency improvement did FairQueue achieve?",
            ],
            [
                doc(
                    "mh016",
                    "cobalt",
                    "Cobalt Database Maintenance",
                    "The Cobalt group maintains the QuasarDB database fork.",
                    ["cobalt", "quasardb", "database"],
                    ["web"],
                ),
                doc(
                    "mh016",
                    "quasardb",
                    "QuasarDB Scheduling Architecture",
                    "QuasarDB uses the FairQueue scheduler.",
                    ["quasardb", "fairqueue", "scheduler"],
                    ["academic", "web"],
                ),
                doc(
                    "mh016",
                    "fairqueue",
                    "FairQueue Tail-Latency Results",
                    "FairQueue reduced tail latency by 31 percent in QuasarDB.",
                    ["fairqueue", "latency", "31"],
                    ["academic"],
                ),
                doc(
                    "mh016",
                    "cobalt-storage",
                    "Cobalt Storage Format",
                    "Cobalt reduced storage use by 4 percent.",
                    ["cobalt", "scheduler", "latency"],
                    ["academic"],
                ),
                doc(
                    "mh016",
                    "lifo",
                    "LIFO Queue Baseline",
                    "LIFO increased tail latency by 12 percent.",
                    ["lifo", "latency", "31"],
                    ["web"],
                ),
            ],
            ["cobalt", "quasardb", "fairqueue"],
            ["cobalt-storage", "lifo"],
        )
    )
    cases.append(
        make_case(
            "mh017",
            "materials",
            "What corrosion-rate reduction was measured for the treatment applied to the fastener specified in the Tidal bridge?",
            "ZincSeal reduced corrosion rate by 43 percent on F9 fasteners.",
            [
                "Which fastener is specified in the Tidal bridge?",
                "Which treatment was applied to the F9 fastener?",
                "What corrosion-rate reduction did ZincSeal achieve?",
            ],
            [
                doc(
                    "mh017",
                    "tidal",
                    "Tidal Bridge Fastener Specification",
                    "The Tidal bridge specifies the F9 fastener.",
                    ["tidal", "f9", "fastener"],
                    ["web"],
                ),
                doc(
                    "mh017",
                    "f9",
                    "F9 Surface Treatment Experiment",
                    "Researchers applied ZincSeal treatment to F9 fasteners.",
                    ["f9", "zincseal", "treatment"],
                    ["academic"],
                ),
                doc(
                    "mh017",
                    "zincseal",
                    "ZincSeal Corrosion Results",
                    "ZincSeal reduced corrosion rate by 43 percent on F9 fasteners.",
                    ["zincseal", "corrosion", "43"],
                    ["academic", "web"],
                ),
                doc(
                    "mh017",
                    "tidal-load",
                    "Tidal Bridge Load Test",
                    "Tidal bridge load capacity rose 7 percent.",
                    ["tidal", "treatment", "corrosion"],
                    ["web"],
                ),
                doc(
                    "mh017",
                    "alumseal",
                    "AlumSeal Corrosion Test",
                    "AlumSeal reduced corrosion by 20 percent on aluminum.",
                    ["alumseal", "corrosion", "43"],
                    ["academic"],
                ),
            ],
            ["tidal", "f9", "zincseal"],
            ["tidal-load", "alumseal"],
        )
    )
    cases.append(
        make_case(
            "mh018",
            "public-health",
            "Which screening protocol reduced missed cases in the clinic network adopting the guideline developed at Northgate University?",
            "The S2 screening protocol reduced missed cases by 24 percent at CareLink.",
            [
                "Which guideline was developed at Northgate University?",
                "Which clinic network adopted the G4 guideline?",
                "Which screening protocol reduced missed cases at CareLink and by how much?",
            ],
            [
                doc(
                    "mh018",
                    "northgate",
                    "Northgate Screening Guideline",
                    "Northgate University developed the G4 screening guideline.",
                    ["northgate", "g4", "guideline"],
                    ["academic"],
                ),
                doc(
                    "mh018",
                    "carelink",
                    "CareLink Guideline Adoption",
                    "The CareLink clinic network adopted the G4 guideline.",
                    ["carelink", "g4", "clinic"],
                    ["web"],
                ),
                doc(
                    "mh018",
                    "s2",
                    "S2 Screening Protocol Trial",
                    "The S2 protocol reduced missed cases by 24 percent at CareLink.",
                    ["s2", "carelink", "24"],
                    ["academic", "web"],
                ),
                doc(
                    "mh018",
                    "g4-cost",
                    "G4 Guideline Cost Study",
                    "G4 reduced appointment costs by 3 percent.",
                    ["g4", "screening", "missed"],
                    ["academic"],
                ),
                doc(
                    "mh018",
                    "s1",
                    "S1 Screening Baseline",
                    "S1 reduced missed cases by 8 percent in another network.",
                    ["s1", "screening", "24"],
                    ["web"],
                ),
            ],
            ["northgate", "carelink", "s2"],
            ["g4-cost", "s1"],
        )
    )
    two_hop = {
        "mh002": (
            "Which basin contains the city whose water utility adopted Sierra sensors?",
            "Bellwether lies within the Meridian river basin.",
        ),
        "mh004": (
            "Which cache format did the team behind the Quill datastore choose?",
            "The Northstar team chose PackedRow for its shared cache format.",
        ),
        "mh006": (
            "Which hospital network uses the triage model validated at Saint Aurelia?",
            "Harbor Health uses the T3 triage model across its network.",
        ),
        "mh008": (
            "Which battery chemistry was deployed at the station served by North Cable?",
            "Harbor station deployed the IronFlow battery chemistry.",
        ),
        "mh010": (
            "Which subsidy did the region containing Port Lumen adopt?",
            "Westreach adopted the R2 employment subsidy.",
        ),
        "mh012": (
            "Which ambiguity was identified in the corpus used to train the Babel-7 parser?",
            "ScopeBank annotations contain scope ambiguity in nested clauses.",
        ),
        "mh014": (
            "Which irrigation method is used in the district downstream of Grey Dam?",
            "Sunfield farms use pulse irrigation for millet.",
        ),
        "mh016": (
            "Which scheduler is used by the database fork maintained by the Cobalt group?",
            "QuasarDB uses the FairQueue scheduler.",
        ),
        "mh018": (
            "Which clinic network adopted the guideline developed at Northgate University?",
            "The CareLink clinic network adopted the G4 guideline.",
        ),
    }
    for case in cases:
        if case["case_id"] not in two_hop:
            continue
        question, answer = two_hop[case["case_id"]]
        terminal_doc = case["evidence_doc_ids"][-1]
        case["question"] = question
        case["answer"] = answer
        case["subquestions"] = case["subquestions"][:2]
        case["evidence_doc_ids"] = case["evidence_doc_ids"][:2]
        case["distractor_doc_ids"] = [*case["distractor_doc_ids"], terminal_doc]
        case["hop_count"] = 2
    return cases


if __name__ == "__main__":
    output = Path(__file__).parent / "issue_913_multihop.json"
    payload = {
        "schema_version": 1,
        "gold_provenance": "manually authored synthetic cases and evidence sets",
        "cases": build_cases(),
    }
    output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(payload['cases'])} cases to {output}")
