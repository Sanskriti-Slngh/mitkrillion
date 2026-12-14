"""MIT-specific prompt candidates. Each row is ordered from familiar to niche.

These are provisional editorial estimates, not measured player frequencies.
Sources are attached at the question and answer level. Expand and review regularly.
"""
import copy

MAP = 'https://web.mit.edu/facilities/maps/campusmap_index.pdf'
HACKS = 'https://hacks.mit.edu/Hacks/by_year/chronology.html'
NOBEL = 'https://physics.mit.edu/about-physics/nobel-prize/'
HOUSING = 'https://housing.mit.edu/residences'
STUDENT = 'https://en.wikipedia.org/wiki/Traditions_and_student_activities_at_MIT'
INSTITUTES = 'https://en.wikipedia.org/wiki/Category:Massachusetts_Institute_of_Technology_research_institutes'
COURSES = 'https://mitadmissions.org/discover/the-mit-education/majors-minors/'

# Aliases in a row identify one answer, not separate answers.
DATA = [
 ('DOME HACKS', 'Name something that hackers have put on MIT’s Great Dome.', HACKS, [
  'police car|campus police car|police cruiser', 'cow|hilltop cow', 'TARDIS|doctor who tardis', 'fire truck|fire engine',
  'Apollo lunar module|lunar module|apollo', 'Wright Flyer|wright brothers plane', 'the One Ring|one ring|lord of the rings ring',
  'pirate flag', 'Batman symbol|bat signal|batman logo', 'Pac-Man|pacman', 'solar powered subway car|subway car',
  'Triforce|zelda triforce', 'Olympic medal|torino 2006 medal', 'MOM heart|mom on the dome']),
 ('NOBEL CONNECTIONS', 'Name a Nobel laureate on MIT Physics’ list of MIT-connected laureates.', NOBEL, [
  'Richard Feynman|feynman|richard p feynman', 'Rainer Weiss|weiss', 'Wolfgang Ketterle|ketterle', 'Frank Wilczek|wilczek',
  'Murray Gell-Mann|gell mann', 'Andrea Ghez|ghez', 'Steven Weinberg|weinberg', 'George Smoot|smoot',
  'Samuel Ting|samuel chao chung ting', 'Burton Richter|richter', 'Adam Riess|adam g riess', 'Eric Cornell|eric a cornell',
  'Carl Wieman|carl e wieman', 'Robert Laughlin|robert b laughlin', 'William Phillips|william d phillips',
  'Clifford Shull|clifford g shull', 'Jerome Friedman|jerome i friedman', 'Henry Kendall|henry w kendall',
  'Norman Ramsey|norman f ramsey', 'Jack Steinberger|steinberger', 'John Van Vleck|john hasbrouck van vleck',
  'John Robert Schrieffer|john schrieffer', 'Luis Alvarez|luis w alvarez', 'Hans Bethe|hans albrecht bethe',
  'Charles Townes|charles hard townes', 'Isidor Rabi|i i rabi|isidor isaac rabi']),
 ('CAMPUS MAP', 'Name a named MIT building or facility shown on the campus map.', MAP, [
  'Stata Center|stata|building 32', 'Kresge Auditorium|kresge', 'Stratton Student Center|student center|w20',
  'Green Building|building 54', 'Hayden Library|hayden', 'Zesiger Sports and Fitness Center|zesiger|z center|z-centre',
  'Walker Memorial|walker', 'MIT Chapel|chapel', 'Rogers Building|building 7', 'Maclaurin Buildings|maclaurin',
  'Wiesner Building|wiesner|e15', 'Koch Institute|koch institute for integrative cancer research', 'Landau Building|landau',
  'Dreyfus Building|dreyfus', 'Bush Building|vannevar bush building', 'Compton Laboratories|compton labs',
  'Guggenheim Aeronautical Laboratory|guggenheim lab', 'Dorrance Building|dorrance', 'Fairchild Building|fairchild',
  'McNair Building|mcnair', 'Hermann Building|hermann', 'Homberg Building|homberg', 'Muckley Building|muckley',
  'The Simons Building|simons building', 'Linde Music Building|linde', 'Whitaker Building|whitaker', 'Wright Brothers Wind Tunnel|wright brothers tunnel']),
 ('WEST CAMPUS', 'Name an MIT facility whose campus building number starts with W.', MAP, [
  'Stratton Student Center|student center|w20', 'Kresge Auditorium|kresge|w16', 'Simmons Hall|simmons|w79',
  'Baker House|baker|w7', 'Zesiger Sports and Fitness Center|z center|zesiger|w35', 'MacGregor House|macgregor|w61',
  'Maseeh Hall|maseeh|w1', 'McCormick Hall|mccormick|w4', 'Burton-Conner House|burton conner|bc|w51',
  'New House|w70', 'Tang Residence Hall|tang hall|w84', 'Westgate|w85', 'Linde Music Building|linde|w18',
  'Johnson Athletics Center|johnson athletics|w34', 'du Pont Athletic Center|du pont athletic center|w32',
  'Rockwell Cage|rockwell|w33', 'Resch Boathouse|resch|w8', 'Carr Indoor Tennis Facility|carr tennis|w53']),
 ('DORM LORE', 'Name one of MIT’s undergraduate residence halls listed in its housing guide.', HOUSING, [
  'Simmons Hall|simmons', 'Baker House|baker', 'East Campus|ec', 'Maseeh Hall|maseeh', 'Next House|next',
  'MacGregor House|macgregor', 'Burton-Conner House|burton conner|bc', 'New House', 'New Vassar|vassar',
  'McCormick Hall|mccormick', 'Random Hall|random']),
 ('CAMPUS CULTURE', 'Name an MIT student group, publication, or event documented in the student-life history.', STUDENT, [
  'MIT Mystery Hunt|mystery hunt', 'HackMIT', 'The Tech', 'WMBR|walker memorial basement radio',
  'Student Information Processing Board|sipb', 'MIT Outing Club|outing club', 'MIT Science Fiction Society|mitsfs',
  'Lecture Series Committee|lsc', 'MIT Emergency Medical Services|mit ems|ems', 'TechX',
  'MakeMIT', 'Blueprint', 'xFair', 'THINK', 'ProjX', 'MIT Assassins Guild|assassins guild',
  'MIT Radio Society|w1mx', 'MIT 100K Entrepreneurship Competition|mit 100k|100k',
  'Harvard MIT Mathematics Tournament|hmmt', 'MIT Undergraduate Research Journal|murj']),
 ('COURSE NUMBERS', 'Name an MIT numbered course of study. Give the course number or field.', COURSES, [
  'Course 6|6|eecs|electrical engineering and computer science', 'Course 2|2|mechanical engineering',
  'Course 18|18|mathematics|math', 'Course 8|8|physics', 'Course 7|7|biology',
  'Course 14|14|economics', 'Course 16|16|aeroastro|aeronautics and astronautics',
  'Course 4|4|architecture', 'Course 5|5|chemistry', 'Course 3|3|materials science and engineering',
  'Course 9|9|brain and cognitive sciences', 'Course 10|10|chemical engineering',
  'Course 1|1|civil and environmental engineering', 'Course 11|11|urban studies and planning',
  'Course 12|12|earth atmospheric and planetary sciences|eaps', 'Course 15|15|management',
  'Course 17|17|political science', 'Course 20|20|biological engineering',
  'Course 21|21|humanities', 'Course 22|22|nuclear science and engineering',
  'Course 24|24|linguistics and philosophy']),
 ('MIT RESEARCH', 'Name an institute or research center listed in Wikipedia’s MIT research category.', INSTITUTES, [
  'Broad Institute|broad', 'Whitehead Institute|whitehead',
  'Koch Institute for Integrative Cancer Research|koch institute', 'McGovern Institute for Brain Research|mcgovern institute',
  'Picower Institute for Learning and Memory|picower institute', 'MIT Kavli Institute|kavli institute',
  'Abdul Latif Jameel Poverty Action Lab|j pal|j-pal', 'Center for Bits and Atoms|cba',
  'MIT Center for Collective Intelligence|center for collective intelligence', 'MIT Center for Theoretical Physics|center for theoretical physics',
  'MIT Center for International Studies|center for international studies', 'MIT Center for Information Systems Research|cisr',
  'Institute for Medical Engineering and Science|imes', 'Ragon Institute|ragon',
  'Center for Biological and Computational Learning|cbcl', 'Center for Civic Media|civic media',
  'Dibner Institute for the History of Science and Technology|dibner institute']),
 ('HACKS 2006', 'Name something from the Hack Gallery’s record of MIT hacks during 2006.', HACKS, [
  'Caltech cannon|fleming cannon|cannon', 'fire truck|fire engine', 'Batman symbol|bat signal',
  'Triforce|zelda triforce', 'VOMIT sign|vomit', 'Gehry Christmas tree|stata christmas tree',
  'Torino Olympic medal|olympic medal', 'Huge Ego scoreboard|huge ego',
  'Linux penguins|peace love linux', 'giant food replicas|huge food replicas']),
 ('NOBEL HISTORY', 'Name someone on MIT Physics’ Nobel list who received a Nobel before 1980.', NOBEL, [
  'Richard Feynman|feynman|richard p feynman', 'Steven Weinberg|weinberg', 'Murray Gell-Mann|gell mann',
  'Samuel Ting|samuel chao chung ting', 'Burton Richter|richter', 'John Robert Schrieffer|john schrieffer',
  'Luis Alvarez|luis w alvarez', 'Hans Bethe|hans albrecht bethe', 'Julian Schwinger|schwinger',
  'Charles Townes|charles hard townes', 'William Shockley|william bradford shockley',
  'Edward Purcell|e m purcell', 'Edwin McMillan|edwin m mcmillan', 'Isidor Rabi|i i rabi|isidor isaac rabi',
  'John Van Vleck|john hasbrouck van vleck'])
]

# More focused question variants use documented subsets, rather than arbitrary
# letter constraints. The source context remains explicit in each prompt.
def _variant(base, category, prompt, names):
    row = next(item for item in DATA if item[0] == base)
    wanted = {name.casefold() for name in names}
    entries = [entry for entry in row[3] if entry.split('|')[0].casefold() in wanted]
    if len(entries) != len(wanted):
        raise ValueError(f'Missing curated answers for {category}')
    DATA.append((category, prompt, row[2], entries))

_variant('DOME HACKS', 'DOME HACKS 1990–2009',
         'Name a Great Dome hack documented between 1990 and 2009.',
         ['police car', 'fire truck', 'Apollo lunar module', 'Wright Flyer', 'the One Ring', 'pirate flag',
          'Batman symbol', 'solar powered subway car', 'Triforce', 'Olympic medal', 'MOM heart'])
_variant('NOBEL CONNECTIONS', 'NOBEL FACULTY',
         'Name a Nobel laureate who served on the MIT Physics faculty, according to MIT Physics.',
         ['Rainer Weiss', 'Wolfgang Ketterle', 'Frank Wilczek', 'Steven Weinberg', 'Samuel Ting',
          'Clifford Shull', 'Jerome Friedman', 'Henry Kendall', 'Charles Townes'])
_variant('CAMPUS MAP', 'CENTRAL CAMPUS',
         'Name a named MIT facility in a numbered building from 1 through 39.',
         ['Stata Center', 'Rogers Building', 'Maclaurin Buildings', 'Dreyfus Building', 'Bush Building',
          'Compton Laboratories', 'Guggenheim Aeronautical Laboratory', 'Dorrance Building', 'Fairchild Building',
          'McNair Building', 'The Simons Building', 'Wright Brothers Wind Tunnel'])
_variant('CAMPUS CULTURE', 'TECHX AND SIPB',
         'Name a group, event, or program associated with TechX or SIPB in MIT’s student-life history.',
         ['Student Information Processing Board', 'TechX', 'HackMIT', 'MakeMIT', 'Blueprint', 'xFair', 'THINK', 'ProjX'])
_variant('MIT RESEARCH', 'MIT INSTITUTES',
         'Name an MIT-related research center whose name includes “Institute”.',
         ['Broad Institute', 'Whitehead Institute', 'Koch Institute for Integrative Cancer Research',
          'McGovern Institute for Brain Research', 'Picower Institute for Learning and Memory', 'MIT Kavli Institute',
          'Institute for Medical Engineering and Science', 'Ragon Institute', 'Dibner Institute for the History of Science and Technology'])


def assign_tiers(answers):
    """Assign a visible editorial baseline, with the required minimums and one top answer."""
    n = len(answers)
    if n < 7:
        raise ValueError('A prompt needs at least seven distinct answers')
    extra = n - 7
    pset = 1 + extra // 3
    ihtfp = 2 + (extra + 1) // 3
    hack = n - 2 - pset - ihtfp - 1
    return [10] * 2 + [30] * pset + [60] * ihtfp + [85] * hack + [100]


def curated_questions():
    output = []
    for category, prompt, url, entries in DATA:
        scores = assign_tiers(entries)
        answers = [[entry.split('|'), score, {'url': url, 'views': None, 'method': 'editorial'}] for entry, score in zip(entries, scores)]
        output.append({'category': category, 'prompt': prompt, 'answers': answers,
                       'source': {'title': 'Source for ' + category, 'url': url},
                       'scoring': 'Editorial familiarity estimates, not live player counts. Exactly one answer is designated Brass Rat.',
                       'coverage': 'The list is a reviewed starting set and may not contain every valid answer.'})
    return copy.deepcopy(output)
