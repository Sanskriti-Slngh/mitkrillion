"""People question configuration: Wikidata award and occupation IDs, verified by label.

Phrases complete prompts such as "Name an MIT alum who {predicate}." Keep IDs here
in sync with Wikidata; `python3 generate_daily.py --inventory` reports what each yields.
"""

# Wikidata item ID -> predicate completing "Name an MIT alum who …".
AWARDS = {
    'Q38104': 'won the Nobel Prize in Physics',
    'Q44585': 'won the Nobel Prize in Chemistry',
    'Q80061': 'won the Nobel Prize in Physiology or Medicine',
    'Q47170': 'won the Nobel Memorial Prize in Economic Sciences',
    'Q35637': 'won the Nobel Peace Prize',
    'Q37922': 'won the Nobel Prize in Literature',
    'Q185667': 'won the Turing Award',
    'Q1543268': 'received a MacArthur “genius” Fellowship',
    'Q737051': 'received the National Medal of Science',
    'Q937629': 'received the National Medal of Technology and Innovation',
    'Q1366018': 'was inducted into the National Inventors Hall of Fame',
    'Q1204346': 'was a Rhodes Scholar',
    'Q839677': 'won the John Bates Clark Medal',
    'Q678414': 'won the IEEE Medal of Honor',
    'Q6055547': 'was inducted into the Internet Hall of Fame',
    'Q473292': 'won the Marconi Prize',
    'Q15631401': 'was elected a Fellow of the Royal Society',
    'Q1316544': 'received a Guggenheim Fellowship',
    'Q4286902': 'received the NASA Distinguished Service Medal',
    'Q28835': 'won the Fields Medal',
    'Q29545180': 'was named a Computer History Museum Fellow',
}

# The Nobel prizes also form one combined pool ("any Nobel Prize").
NOBELS = ('Q38104', 'Q44585', 'Q80061', 'Q47170', 'Q35637', 'Q37922')

# Wikidata occupation ID -> noun phrase ("Name an MIT alum who became {phrase}.")
OCCUPATIONS = {
    'Q11631': 'an astronaut',
    'Q82955': 'a politician',
    'Q188094': 'an economist',
    'Q36180': 'a writer',
    'Q131524': 'an entrepreneur',
    'Q43845': 'a businessperson',
    'Q42973': 'an architect',
    'Q33999': 'an actor',
    'Q82594': 'a computer scientist',
    'Q169470': 'a physicist',
    'Q170790': 'a mathematician',
    'Q205375': 'an inventor',
    'Q11063': 'an astronomer',
    'Q189290': 'a military officer',
    'Q193391': 'a diplomat',
    'Q593644': 'a chemist',
    'Q1028181': 'a painter',
    'Q639669': 'a musician',
    'Q2095549': 'an aircraft pilot',
    'Q177220': 'a singer',
}

# Every MIT president, with English Wikipedia article titles for pageview scoring.
# Source: https://en.wikipedia.org/wiki/List_of_presidents_of_the_Massachusetts_Institute_of_Technology
PRESIDENTS = [
    'William Barton Rogers', 'John Daniel Runkle', 'Francis Amasa Walker', 'James Mason Crafts',
    'Henry Smith Pritchett', 'Richard Cockburn Maclaurin', 'Ernest Fox Nichols', 'Samuel Wesley Stratton',
    'Karl Taylor Compton', 'James Rhyne Killian', 'Julius Adams Stratton', 'Howard Wesley Johnson',
    'Jerome Wiesner', 'Paul E. Gray', 'Charles M. Vest', 'Susan Hockfield', 'L. Rafael Reif', 'Sally Kornbluth',
]
PRESIDENTS_SOURCE = 'https://en.wikipedia.org/wiki/List_of_presidents_of_the_Massachusetts_Institute_of_Technology'
