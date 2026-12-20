import time

# Legacy modes are retained during the frontend migration.
QUESTION_MODES = (
    "text",
    "human",
    "tts",
    "audio_trivia",
    "text_trivia",
    "mixed_trivia",
)

TRIVIA_MODES = (
    "audio_trivia",
    "text_trivia",
    "mixed_trivia",
)

QUESTION_CATEGORIES = (
    "any",
    "geo",
    "name",
    "person",
    "element",
    "pop",
    "sound",
)


AUDIO_TRIVIA_CATEGORIES = QUESTION_CATEGORIES

TEXT_TRIVIA_CATEGORIES = (
    "any",
    "Literature",
    "History",
    "Science",
    "Fine Arts",
    "Mythology",
    "Social Science",
    "Philosophy",
    "Trash",
    "Geography",
    "Religion",
    "Current Events",
)



# JEOPARDY_QUESTION_FORMAT_V1
QUESTION_FORMATS = ("any", "pyramidal", "single_clue")

JEOPARDY_TEXT_CATEGORIES = ('any', 'History', 'Politics & Government', 'Geography', 'Science & Technology', 'Literature', 'Fine Arts', 'Music', 'Movies & Television', 'Pop Culture & Entertainment', 'Sports & Games', 'Religion', 'Mythology & Folklore', 'Language & Wordplay', 'Business & Economics', 'Food & Lifestyle', 'General Knowledge', 'Animals & Nature', 'Philosophy', 'Social Science', 'Current Events')

class Lobby:
    def __init__(self, initial_player, code, gamemode, auth_token):
        self.settings = {
            "players": [initial_player],  # List of players
            "code": code,  # room code
            "teams": 0,  # Number of teams
            "max_players": 8,  # maximum total number of players in lobby
            "rounds": 1,  # number of rounds
            "questions_num": 3,  # number of questions per round
            "gap_time": 5,  # time between questions
            "post_buzz_time": 5,  # time after questions players can still buzz
            # New games default to Audio Trivia.
            # Legacy modes remain accepted for compatibility.
            "question_mode": "audio_trivia",
            "reader_mode": "tts",
            "question_format": "any",
            "difficulty_range": "any",
            "question_category": "any",
            "audio_category": "any",
            "text_category": "any",
            "spoken_feedback": True,
        }
        self.start_time = time.time()
        self.auth_token = auth_token
        self.gamemode = gamemode
        self.game_started = False
        self.participant_uids = {}

    # returns list of players (no team indication)
    def get_players_list(self):
        if self.settings['teams'] <= 0:
            return self.settings['players']
        elif self.settings['teams'] >= 2:
            players_list = []
            for team in self.settings['players']:
                for player in team:
                    players_list.append(player)
            return players_list

    # Updates lobby settings
    def update_settings(self, settings):
        # TODO Clean input
        for setting in settings:
            if setting == 'teams':  # adjust players list depending on team number
                if self.settings['teams'] != settings['teams']:
                    if settings['teams'] == 2:
                        self.settings['players'] = [self.settings['players'], []]
                    elif settings['teams'] == 0:
                        players_list = []
                        for team in self.settings['players']:
                            for player in team:
                                players_list.append(player)
                        self.settings['players'] = players_list

            if setting == 'question_mode' and settings[setting] not in QUESTION_MODES:
                continue  # an unknown mode would reach the HLS server and every client
            if setting == "question_format":
                if settings[setting] not in QUESTION_FORMATS:
                    continue

            if setting == "difficulty_range":
                if settings[setting] not in (
                    "any", "0,0", "0,1", "1,1", "1,2", "2,2"
                ):
                    continue

            if setting == "reader_mode":
                if settings[setting] not in ("human", "tts"):
                    continue

            if setting == "question_category" and settings[setting] not in QUESTION_CATEGORIES:
                continue
            if setting == "audio_category":
                if settings[setting] not in AUDIO_TRIVIA_CATEGORIES:
                    continue

            if setting == "text_category":
                if (
                    settings[setting] not in TEXT_TRIVIA_CATEGORIES
                    and settings[setting] not in JEOPARDY_TEXT_CATEGORIES
                ):
                    continue

            if setting == "spoken_feedback":
                if not isinstance(settings[setting], bool):
                    continue
            if setting in self.settings:
                self.settings[setting] = settings[setting]


        # Keep the selected category compatible with the
        # requested question format.

        question_format = self.settings.get(
            "question_format", "any"
        )

        category = self.settings.get(
            "text_category", "any"
        )

        legacy_to_jeopardy = {
            "Science": "Science & Technology",
            "Mythology": "Mythology & Folklore",
            "Trash": "Pop Culture & Entertainment"
        }

        jeopardy_to_legacy = {
            value: key
            for key, value in legacy_to_jeopardy.items()
        }

        if question_format == "pyramidal":

            category = jeopardy_to_legacy.get(
                category, category
            )

            if category not in TEXT_TRIVIA_CATEGORIES:
                category = "any"

        elif question_format == "single_clue":

            category = legacy_to_jeopardy.get(
                category, category
            )

            if category not in JEOPARDY_TEXT_CATEGORIES:
                category = "any"

        self.settings["text_category"] = category

    # Returns current lobby state
    def state(self):
        return self.settings

    # Removes player from lobby
    def leave(self, username):
        if self.settings['teams'] <= 0:
            self.settings['players'].remove(username)
        else:
            for team in self.settings['players']:
                if username in team:
                    team.remove(username)

    # Adds player to lobby
    def join(self, username):
        # Check does not exceed max players
        if len(self.settings['players']) >= self.settings['max_players']:
            return False
        if self.settings['teams'] <= 0:
            self.settings['players'].append(username)
        else:
            self.settings['players'][0].append(username)
        return True

    def switch_team(self, username):
        if self.settings['teams'] < 2:
            return False
        if username in self.settings['players'][0]:
            self.settings['players'][0].remove(username)
            self.settings['players'][1].append(username)
            return True
        elif username in self.settings['players'][1]:
            self.settings['players'][1].remove(username)
            self.settings['players'][0].append(username)
            return True
        else:
            return False